#!/usr/bin/env python3
"""Run on the host: python3 -m unittest discover -s tests -v.

Uses real bubblewrap for filesystem/namespace checks and temporary command
recorders for display policy checks, without opening a game window.
"""
import contextlib
import ctypes
import errno
import fcntl
import glob
import importlib.util
from importlib.machinery import SourceFileLoader
import io
import ipaddress
import json
import os
import re
import runpy
import resource
from pathlib import Path
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import drop_settings, repo_path, takes_turns
VIRTIO_ICD = f"/usr/share/vulkan/icd.d/virtio_icd.{os.uname().machine}.json"
# Stands in for bwrap: prints the game's arguments for the test to read. The
# virtualized GPU's render server has a bwrap of its own, which no container
# can be relied on to make a pid namespace and /proc for; its arguments are
# logged beside this script and its command run as is.
RECORDING_BWRAP = r'''#!/usr/bin/python3
import json, os, sys
from pathlib import Path
if sys.argv[1:] == ["--help"]:
    print("--overlay")
elif "--socket-path" in sys.argv:
    import ctypes
    with open(Path(__file__).with_name("server-bwrap.log"), "a") as log:
        log.write(json.dumps(sys.argv[1:]) + "\n")
    opts = sys.argv[1:sys.argv.index("--")]
    binds = {}
    seccomp_fd = None
    i = 0
    while i < len(opts):
        if opts[i] in ("--bind", "--ro-bind", "--dev-bind",
                       "--bind-try", "--ro-bind-try", "--dev-bind-try") and i + 2 < len(opts):
            binds[opts[i + 2]] = opts[i + 1]
            i += 3
        elif opts[i] == "--seccomp" and i + 1 < len(opts):
            seccomp_fd = int(opts[i + 1])
            i += 2
        else:
            i += 1
    if seccomp_fd is not None:
        prog_bytes = os.read(seccomp_fd, 65536)
        os.close(seccomp_fd)
        class SockFprog(ctypes.Structure):
            _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p,
                               ctypes.c_ulong, ctypes.c_ulong]
        buf = ctypes.create_string_buffer(prog_bytes, len(prog_bytes))
        prog = SockFprog(len(prog_bytes) // 8, ctypes.addressof(buf))
        if libc.prctl(38, 1, None, 0, 0) < 0 or libc.prctl(22, 2, ctypes.addressof(prog), 0, 0) < 0:
            sys.exit(126)
    def remap(arg):
        if arg in binds:
            return binds[arg]
        for dst, src in binds.items():
            if arg.startswith(dst + "/"):
                return src + arg[len(dst):]
        return arg
    command = [remap(a) for a in sys.argv[sys.argv.index("--") + 1:]]
    os.execv(command[0], command)
else:
    print(json.dumps(sys.argv[1:]))
'''


def godot_pack(version="4.2.2", files=()):
    """A Godot 4.x pack (format 2, offsets from the pack's start as 4.4
    writes them); FILES are (path, file flags[, contents]) tuples."""
    major, minor, patch = (int(part) for part in version.split("."))
    files = [(path, flags, rest[0] if rest else b"") for path, flags, *rest in files]
    head = 20 + 12 + 64
    data_start = head + 4 + sum(4 + len(path.encode()) + 36 for path, _, _ in files)
    entries, data = b"", b""
    for path, flags, contents in files:
        entries += (struct.pack("<I", len(path.encode())) + path.encode()
                    + struct.pack("<QQ16s", len(data), len(contents), b"\0" * 16)
                    + struct.pack("<I", flags))
        data += contents
    return (struct.pack("<4sIIII", b"GDPC", 2, major, minor, patch)
            + struct.pack("<IQ", 2, data_start) + b"\0" * 64
            + struct.pack("<I", len(files)) + entries + data)


def project_binary(settings):
    """A Godot project.binary holding SETTINGS, (key, value) pairs of bools
    and strings."""
    data = b"ECFG" + struct.pack("<I", len(settings))
    for key, value in settings:
        if isinstance(value, bool):
            raw = struct.pack("<II", 1, value)
        else:
            text = value.encode("utf-8")
            raw = struct.pack("<II", 4, len(text)) + text + b"\0" * (-len(text) % 4)
        data += struct.pack("<I", len(key)) + key.encode() + struct.pack("<I", len(raw)) + raw
    return data


def custom_user_dir(folder, name="Quest"):
    """The settings of a Godot project with a user folder of its own."""
    return [("application/config/name", name),
            ("application/config/use_custom_user_dir", True),
            ("application/config/custom_user_dir_name", folder)]


def load_seccomp():
    # A script without .py, so spelled out; no bytecode left next to it.
    loader = SourceFileLoader("sandbox_seccomp", str(repo_path("sandbox-seccomp")))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    sys.dont_write_bytecode, saved = True, sys.dont_write_bytecode
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = saved
    return module


def verdict(program, arch, number, *args):
    """What the exported seccomp filter PROGRAM answers to a system call: a
    classic BPF machine with the instructions libseccomp uses."""
    data = struct.pack("<iIQ6Q", number, arch, 0, *args, *[0] * (6 - len(args)))
    insns, at, a = list(struct.iter_unpack("<HBBI", program)), 0, 0
    jumps = {0x15: lambda k: a == k, 0x25: lambda k: a > k, 0x35: lambda k: a >= k, 0x45: lambda k: a & k}
    while True:
        code, yes, no, k = insns[at]
        at += 1
        if code == 0x20:
            a, = struct.unpack_from("<I", data, k)
        elif code == 0x54:
            a &= k
        elif code == 0x05:
            at += k
        elif code in jumps:
            at += yes if jumps[code](k) else no
        elif code == 0x06:
            return k
        else:
            raise ValueError(f"BPF instruction {code:#x}")


SOCKET_PROBE = r"""
import ctypes, errno, mmap, os, socket, sys


def refused(family, kind=socket.SOCK_DGRAM, pair=False):
    try:
        made = (socket.socketpair if pair else socket.socket)(family, kind)
    except OSError as e:
        return e.errno == errno.EAFNOSUPPORT
    for s in made if pair else (made,):
        s.close()
    return False


def i386(nr, *args, socketcall=0):
    # Raw int 0x80 from 64-bit code, which the kernel takes as an i386
    # syscall; socketcall's argument block has to sit below 4 GiB (MAP_32BIT).
    page = mmap.mmap(-1, 4096, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS | 0x40,
                     prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
    base = ctypes.addressof(ctypes.c_char.from_buffer(page))
    ctypes.memmove(base + 3072, b"tls", 4)
    args = [base + 3072 if a is None else a for a in args]
    ctypes.memmove(base + 2048, (ctypes.c_uint32 * len(args))(*args), 4 * len(args))
    regs = (102, socketcall, base + 2048, 0) if socketcall else (nr, *args)
    code = b"\x53"                                     # push rbx
    for op, value in zip((0xB8, 0xBB, 0xB9, 0xBA), regs):  # mov eax/ebx/ecx/edx
        code += bytes([op]) + value.to_bytes(4, "little")
    code += b"\xcd\x80\x5b\xc3"                        # int 0x80; pop rbx; ret
    ctypes.memmove(base, code, len(code))
    return ctypes.CFUNCTYPE(ctypes.c_int)(base)()


AF_ALG, AF_VSOCK, AF_TIPC, AF_BLUETOOTH, AF_CAN = 38, 40, 30, 31, 29
if sys.argv[1] == "native":
    for family in (socket.AF_UNIX, socket.AF_INET, socket.AF_INET6, socket.AF_NETLINK):
        socket.socket(family, socket.SOCK_DGRAM).close()
    assert all(refused(f) for f in (AF_ALG, AF_VSOCK, AF_TIPC, AF_BLUETOOTH, AF_CAN))
    print("unix inet inet6 netlink open; alg vsock tipc bluetooth can refused")
    # socket() is 41 on x86_64, 198 on aarch64.
    nr = {"x86_64": 41, "aarch64": 198}[os.uname().machine]
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.syscall(nr, ctypes.c_long(1 << 32 | socket.AF_UNIX), socket.SOCK_STREAM, 0)
    assert fd == -1 and ctypes.get_errno() == errno.EAFNOSUPPORT, fd
    assert refused(AF_TIPC, socket.SOCK_SEQPACKET, pair=True)
    for s in socket.socketpair():
        s.close()
    print("high bits refused; socketpair tipc refused")
else:
    SEQPACKET = 5
    print(i386(359, socket.AF_UNIX, socket.SOCK_STREAM, 0),
          i386(359, AF_ALG, SEQPACKET, 0),
          i386(0, socket.AF_UNIX, socket.SOCK_STREAM, 0, socketcall=1),
          i386(0, AF_ALG, SEQPACKET, 0, socketcall=1),
          # Kernel TLS (TCP_ULP) for a TCP socket; None is the address of "tls".
          i386(0, socket.socket().detach(), 6, 31, None, 3, socketcall=14))
"""


PROTOCOL_PROBE = r"""
import ctypes, json, os, socket
libc = ctypes.CDLL(None, use_errno=True)
SOCKET = {"x86_64": 41, "aarch64": 198}[os.uname().machine]
SETSOCKOPT = {"x86_64": 54, "aarch64": 208}[os.uname().machine]


def call(nr, *args):
    ctypes.set_errno(0)
    result = libc.syscall(nr, *map(ctypes.c_long, args))
    if result > 0:
        os.close(result)
    return ctypes.get_errno() if result < 0 else 0


INET, INET6, NETLINK = 2, 10, 16
STREAM, DGRAM, RAW, SEQPACKET, CLOEXEC = 1, 2, 3, 5, 0o2000000
got = {name: call(SOCKET, *args) for name, args in {
    "tcp": (INET, STREAM, 0), "tcp6": (INET6, STREAM, 6), "udp": (INET, DGRAM, 17),
    "udp6": (INET6, DGRAM, 0), "cloexec": (INET, STREAM | CLOEXEC, 6), "ping": (INET, DGRAM, 1),
    "route": (NETLINK, RAW, 0), "uevent": (NETLINK, RAW, 15),
    "sctp": (INET, STREAM, 132), "sctp6": (INET6, STREAM, 132), "mptcp": (INET, STREAM, 262),
    "smc": (INET, STREAM, 256), "l2tp": (INET, DGRAM, 115), "udplite": (INET, DGRAM, 136),
    "seqpacket": (INET, SEQPACKET, 0), "seqpacket-cloexec": (INET6, SEQPACKET | CLOEXEC, 0),
    "dccp": (INET, 6, 0), "dccp6": (INET6, 6 | CLOEXEC, 0), "rdm": (INET, 4, 0),
    "high": (INET, STREAM, 1 << 32 | 132),
    "xfrm": (NETLINK, RAW, 6), "iscsi": (NETLINK, RAW, 8), "netfilter": (NETLINK, RAW, 12),
    "generic": (NETLINK, RAW, 16), "crypto": (NETLINK, RAW, 21)}.items()}
# The kernel makes both sockets before it says that it has no such pairs.
SOCKETPAIR = {"x86_64": 53, "aarch64": 199}[os.uname().machine]
pair = (ctypes.c_int * 2)()
for label, args in {"pair-tcp": (INET, STREAM, 0), "pair-unknown": (INET, STREAM, 254),
                    "pair-sctp": (INET6, STREAM, 132), "pair-crypto": (NETLINK, RAW, 21),
                    "pair-unix": (1, STREAM, 0)}.items():
    got[label] = call(SOCKETPAIR, *args, ctypes.addressof(pair))
tcp = socket.socket()
name = ctypes.create_string_buffer(b"tls")
for label, level in (("tls", 6), ("tls-high", 1 << 32 | 6)):
    got[label] = call(SETSOCKOPT, tcp.fileno(), level, 31, ctypes.addressof(name), 3)
tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
got["nodelay"] = 0
print(json.dumps(got))
"""


class RuntimeAndNetworkPolicyTests(unittest.TestCase):
    def test_architecture_specific_dotnet_root_precedes_generic_root(self):
        source = (repo_path("sandbox-game")).read_text()
        functions = source.split("dotnet_root()", 1)[1].split("\nDOTNET_ARGS=()", 1)[0]
        functions = "dotnet_root()" + functions
        with tempfile.TemporaryDirectory(prefix="sandbox-game-dotnet-test-") as tmp:
            base = Path(tmp)
            generic, specific, explicit = [base / name for name in ("generic", "specific", "explicit")]
            for root in (generic, specific, explicit):
                (root / "host" / "fxr").mkdir(parents=True)
                (root / "shared" / "Microsoft.NETCore.App").mkdir(parents=True)
            for machine, arch in (("x86_64", "X64"), ("aarch64", "ARM64")):
                env = {**os.environ, "DOTNET_ROOT": str(generic), "TEST_ARCH": machine,
                       f"DOTNET_ROOT_{arch}": str(specific)}
                def discover(spec="auto"):
                    return subprocess.run(
                        ["bash", "-c", 'uname() { echo "$TEST_ARCH"; };\n' + functions
                         + '\nfind_dotnet "$1"', "test", spec], env=env,
                        capture_output=True, text=True, check=True).stdout.strip()
                with self.subTest(arch=arch):
                    self.assertEqual(discover(), str(specific))
                    self.assertEqual(discover(str(explicit)), str(explicit))
                    env[f"DOTNET_ROOT_{arch}"] = str(base / "missing")
                    self.assertEqual(discover(), str(generic))
                    env.pop(f"DOTNET_ROOT_{arch}")
                    self.assertEqual(discover(), str(generic))

    def test_host_prohibitions_precede_lan_allowances_for_both_families(self):
        helper = (repo_path("sandbox-game")).read_text().split("NET_HELPER <<'EOF'", 1)[1]
        helper = helper.split("\n", 1)[1].split("\nEOF", 1)[0]
        addresses = ["192.0.2.5", "198.51.100.5", "2001:db8:1::5", "2001:db8:2::5"]
        links = [{"link_type": "ether", "addr_info": [
                    {"local": a, "prefixlen": 24 if ":" not in a else 64,
                     "scope": "global"}]} for a in addresses]
        # A DHCPv6 address is a /128; its network comes as an on-link route.
        links.append({"ifname": "eth1", "link_type": "ether", "addr_info": [
                        {"local": "2001:db8:3::5", "prefixlen": 128, "scope": "global"}]})
        links.append({"ifname": "tun0", "link_type": "none", "addr_info": [
                        {"local": "fdfe:dcba:9876::1", "prefixlen": 126, "scope": "global"}]})
        routes = {"-4": [{"dst": "default", "gateway": "192.0.2.1", "dev": "eth1"},
                         {"dst": "203.0.113.0/24", "dev": "eth1"},
                         {"dst": "198.18.0.0/15", "dev": "tun0"},
                         {"dst": "1.1.1.1", "gateway": "192.0.2.1", "dev": "eth1"},
                         {"dst": "192.0.2.5", "dev": "eth1", "table": "local",
                          "type": "local"}],
                  "-6": [{"dst": "2001:db8:3::/64", "dev": "eth1"},
                         # A network of the home's this machine has no address in yet.
                         {"dst": "2001:db8:5:1::/64", "dev": "eth1"},
                         {"dst": "fe80::/64", "dev": "eth1"}, {"dst": "ff00::/8", "dev": "eth1"},
                         {"dst": "fd10:0:7::/48", "gateway": "fe80::1", "dev": "eth1"},
                         {"dst": "2001:db8:4::/64", "gateway": "fe80::1", "dev": "eth1"},
                         {"dst": "fdfe:dcba:9876::/64", "dev": "tun0"},
                         {"dst": "default", "dev": "tun0", "table": "2022"}]}
        allowed = [["192.0.2.0/24", "", ""], ["198.51.100.0/24", "", ""],
                   ["2001:db8::/32", "tcp", "443"]]
        for whole_lan in ("0", "1"):
            batches = {}
            def run(args, **kwargs):
                if args[1:3] == ["-j", "addr"]:
                    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(links))
                if args[3:4] == ["route"]:
                    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(routes[args[2]]))
                if "-batch" in args:
                    batches[args[1]] = kwargs["input"].splitlines()
                return subprocess.CompletedProcess(args, 0)
            with self.subTest(whole_lan=whole_lan), \
                    mock.patch.object(sys, "argv", ["helper", "123", "169.254.1.1", "pidfile",
                                                    "pasta", "02:00:00:00:00:01", whole_lan,
                                                    json.dumps(allowed),
                                                    json.dumps(["203.0.113.77/32"]), ""]), \
                    mock.patch("shutil.which", return_value="ip"), \
                    mock.patch("os.open", return_value=31), \
                    mock.patch("fcntl.ioctl", return_value=32), \
                    mock.patch("os.fstat", return_value=os.stat("/proc/self/ns/user")), \
                    mock.patch("os.close"), \
                    mock.patch("subprocess.run", side_effect=run):
                exec(compile(helper, "NET_HELPER", "exec"), {})
                for address in addresses:
                    rules = batches["-6" if ":" in address else "-4"]
                    host = next(r for r in rules if f" to {address} prohibit" in r)
                    allowance = next(r for r in rules if "priority 95" in r)
                    self.assertLess(int(host.split()[3]), int(allowance.split()[3]))
                    self.assertLess(rules.index(host), rules.index(allowance))
                # pasta answers only DNS at its address and passes the rest on.
                self.assertEqual([r for r in batches["-4"] if " to 169.254.1.1 " in r],
                                 [f"rule add priority 90 to 169.254.1.1 ipproto {p} dport 53"
                                  " lookup main" for p in ("udp", "tcp")])
                refused = {v: {r.split()[5] for r in batches[v] if "priority 100" in r}
                           for v in ("-4", "-6")}
                if whole_lan == "0":
                    self.assertLessEqual({"198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4",
                                          "240.0.0.0/4"}, refused["-4"])
                    self.assertLessEqual({"2001:db8:2::/64", "2001:db8:3::/64", "fc00::/7",
                                          "ff00::/8", "fec0::/10", "64:ff9b:1::/48",
                                          # The LAN's and a multicast address, by NAT64 and 6to4.
                                          "64:ff9b::c0a8:0/112", "2002:c0a8::/32",
                                          "64:ff9b::e000:0/100"}, refused["-6"])
                # Not the internet behind a router or a tunnel.
                self.assertFalse({"1.1.1.1/32", "198.18.0.0/15"} & refused["-4"])
                self.assertFalse({"2001:db8:4::/64", "fdfe:dcba:9876::/64"} & refused["-6"])
                # What the preferences name (lan_block=) stays refused with --lan.
                self.assertIn("203.0.113.77/32", refused["-4"])
                # So does every IPv6 address that leads to one of these.
                self.assertLessEqual({"64:ff9b::cb00:714d/128", "2002:cb00:714d::/48", "64:ff9b::7f00:0/104",
                                      "2002:7f00::/24", "::ffff:0:0/96", "::ffff:0:0:0/96"}, refused["-6"])
                for address in ("64:ff9b::c000:205/128", "2002:c000:205::/48"):     # 192.0.2.5
                    self.assertIn(f"rule add priority 94 to {address} prohibit", batches["-6"])
                self.assertFalse({"64:ff9b::/96", "2002::/16", "64:ff9b::c612:0/111"} & refused["-6"])
                if whole_lan == "0":
                    # The /48 around each card's address: the home's other
                    # networks. Not around a tunnel's, nor a link-local one.
                    self.assertEqual({r for r in refused["-6"] if r.startswith("2001:") and r.endswith("/48")},
                                     {"2001:db8:1::/48", "2001:db8:2::/48", "2001:db8:3::/48", "2001:db8:5::/48"})
                    self.assertNotIn("fe80::/48", refused["-6"])
                if whole_lan == "1":
                    self.assertEqual(refused["-4"], {"0.0.0.0/8", "203.0.113.77/32"})
                    self.assertEqual(refused["-6"], {
                        "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/104", "2002::/24", "64:ff9b::7f00:0/104",
                        "2002:7f00::/24", "64:ff9b::cb00:714d/128", "2002:cb00:714d::/48"})


    def test_host_link_and_site_addresses_stay_refused_under_lan(self):
        helper = (repo_path("sandbox-game")).read_text().split("NET_HELPER <<'EOF'", 1)[1]
        helper = helper.split("\n", 1)[1].split("\nEOF", 1)[0]

        def run(links, lan):
            def fake(args, **kwargs):
                if args[1:3] == ["-j", "addr"]:
                    return subprocess.CompletedProcess(args, 0, stdout=json.dumps(links))
                if args[3:4] == ["route"]:
                    return subprocess.CompletedProcess(args, 0, stdout="[]")
                return subprocess.CompletedProcess(args, 0)
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["helper", "", "169.254.1.1", "", "pasta",
                                                 "02:00:00:00:00:01", lan, "[]", "[]", ""]), \
                    mock.patch("shutil.which", return_value="ip"), \
                    mock.patch("subprocess.run", side_effect=fake), \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                exec(compile(helper, "NET_HELPER", "exec"), {})
            return json.loads(out.getvalue())

        loopback = {"ifname": "lo", "link_type": "loopback", "addr_info": [
            {"local": "127.0.0.1", "prefixlen": 8, "scope": "host"},
            {"local": "::1", "prefixlen": 128, "scope": "host"}]}
        # IPv4-only, but every such host still has a link-local IPv6 address.
        links = [loopback, {"ifname": "eth0", "link_type": "ether", "addr_info": [
            {"local": "192.0.2.5", "prefixlen": 24, "scope": "global"},
            {"local": "169.254.10.5", "prefixlen": 16, "scope": "link"},
            {"local": "fe80::5", "prefixlen": 64, "scope": "link"}]}]
        out = run(links, "1")
        rules4 = out["rules"]["4"]
        self.assertIn("rule add priority 94 to 192.0.2.5 prohibit", rules4)
        self.assertIn("rule add priority 94 to 169.254.10.5 prohibit", rules4)
        self.assertNotIn("rule add priority 94 to 127.0.0.1 prohibit", rules4)
        self.assertFalse(out["ipv6"], "link-local IPv6 alone must keep pasta on -4")
        # One given to loopback for a service is this machine's too, but no
        # sign of a way out over IPv6.
        loopback["addr_info"] += [{"local": "203.0.113.9", "prefixlen": 32, "scope": "global"},
                                  {"local": "203.0.113.10", "prefixlen": 32, "scope": "host"},
                                  {"local": "203.0.113.11", "prefixlen": 32, "scope": "200"},
                                  {"local": "127.0.0.2", "prefixlen": 8, "scope": "global"},
                                  {"local": "2001:db8:9::9", "prefixlen": 128, "scope": "global"}]
        out = run(links, "1")
        for address in ("203.0.113.9", "203.0.113.10", "203.0.113.11"):
            self.assertIn(f"rule add priority 94 to {address} prohibit", out["rules"]["4"])
        self.assertNotIn("rule add priority 94 to 127.0.0.2 prohibit", out["rules"]["4"])
        self.assertFalse(out["ipv6"])
        self.assertNotIn("6", out["rules"])

        # A global IPv6 address also makes its site and link-local peers
        # refused; loopback's ::1 never is.
        links[1]["addr_info"] += [
            {"local": "2001:db8::5", "prefixlen": 64, "scope": "global"},
            {"local": "fec0::5", "prefixlen": 64, "scope": "site"}]
        out = run(links, "1")
        rules6 = out["rules"]["6"]
        for address in ("2001:db8::5", "fec0::5", "fe80::5", "2001:db8:9::9"):
            self.assertIn(f"rule add priority 94 to {address} prohibit", rules6)
        self.assertNotIn("rule add priority 94 to ::1 prohibit", rules6)
        self.assertTrue(out["ipv6"])

    def test_pasta_names_the_first_ipv4_nameserver_as_its_dns_host(self):
        helper = (repo_path("sandbox-game")).read_text().split("NET_HELPER <<'EOF'", 1)[1]
        helper = helper.split("\n", 1)[1].split("\nEOF", 1)[0]
        real_open = open
        cases = [("# comment\nsearch lan\nnameserver fe80::1%eth0\nnameserver 2001:db8::53\n"
                  "nameserver 127.0.0.53\nnameserver 192.0.2.53\n", "127.0.0.53"),
                 ("nameserver 2001:db8::53\n", None), (None, None)]
        for resolv, expected in cases:
            def fake_open(path, *args, **kwargs):
                if path != "/etc/resolv.conf":
                    return real_open(path, *args, **kwargs)
                if resolv is None:
                    raise FileNotFoundError(path)
                return io.StringIO(resolv)
            pasta_args = []
            def run(args, **kwargs):
                if args[0] == "pasta":
                    pasta_args.append(args)
                return subprocess.CompletedProcess(args, 0, stdout="[]")
            out = io.StringIO()
            with self.subTest(resolv=resolv), \
                    mock.patch.object(sys, "argv", ["helper", "", "169.254.1.1", "", "pasta",
                                                    "02:00:00:00:00:01", "0", "[]", "[]", ""]), \
                    mock.patch("shutil.which", return_value="ip"), \
                    mock.patch("builtins.open", side_effect=fake_open), \
                    mock.patch("subprocess.run", side_effect=run), \
                    contextlib.redirect_stdout(out), \
                    self.assertRaises(SystemExit):
                exec(compile(helper, "NET_HELPER", "exec"), {})
            self.assertEqual(json.loads(out.getvalue())["dns"],
                             ["--dns-forward", "169.254.1.1"]
                             + (["--dns-host", expected] if expected else []))

class HostPythonTests(unittest.TestCase):
    """Python the host runs is isolated (-I): never the current folder's modules."""

    # Every script outside these is checked, so a new one cannot be missed.
    # The last two are third-party bundles .gitignore lets a checkout hold.
    SKIPPED = ("tests", "docs", "handoff", "__pycache__", "mkxp-z", "pgmmv-player-decrypt")
    # Lines that name python3 without running it: (file, text on the line).
    NOT_RUN = (
        ("install.sh", "needs python3 and libseccomp.so.2"),
        ("microvm/build-sommelier.sh", "for tool in "),
        ("microvm/build-sommelier.sh", "missing python3 jinja2"),
        ("virtual-gpu/desktop-venus-check.sh", "for tool in "),
    )
    # python3 or sys.executable, not part of a longer name (python3-Jinja2,
    # python3.13), and -I as the very next argument, in shell or a Python list.
    # "[sys.executable, [sys.executable, ..." is execv's program, then its argv.
    PYTHON = re.compile(r"(?<![-.\w])(?:python3|sys\.executable)\b(?![-.\w])(?!, \[sys\.executable)")
    ISOLATED = re.compile(r"""[")']*,? +["']?-I\b""")
    # Linux hands over everything after the interpreter as one argument, so
    # "env python3 -I" and "python3 -I -u" do not start at all.
    SHEBANGS = ("#!/usr/bin/env -S python3 -I", "#!/usr/bin/python3 -I")

    @classmethod
    def skipped(cls, part):
        return part in cls.SKIPPED or part.startswith(".")

    @classmethod
    def files(cls, root):
        """Repo-relative paths of the files that belong to the checkout at
        root: git's list, new files included and ignored ones left out, or
        everything there without a usable git, as in a release archive."""
        if (root / ".git").exists():
            try:
                listed = subprocess.run(
                    ["git", "-C", str(root), "ls-files", "-z",
                     "--cached", "--others", "--exclude-standard"],
                    capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                listed = None
            if listed is not None and listed.returncode == 0:
                paths = {Path(os.fsdecode(name)) for name in listed.stdout.split(b"\0") if name}
                return sorted(path for path in paths if not any(map(cls.skipped, path.parts)))
        found = []
        for folder, folders, files in os.walk(root):
            folders[:] = [name for name in folders if not cls.skipped(name)]
            found += [Path(folder, name).relative_to(root)
                      for name in files if not cls.skipped(name)]
        return sorted(found)

    @classmethod
    def scripts(cls):
        """(repo-relative name, text) of every script or text file."""
        for name in cls.files(ROOT):
            path = ROOT / name
            if path.suffix == ".md" or path.is_symlink() or not path.is_file():
                continue
            data = path.read_bytes()
            if b"\0" not in data:
                yield str(name), data.decode("utf-8", "replace")

    @classmethod
    def unisolated(cls, name, text):
        """The lines of a script that run Python without -I, as (number, line)."""
        found = []
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#!"):
                if cls.PYTHON.search(stripped) and stripped not in cls.SHEBANGS:
                    found.append((number, stripped))
                continue
            if stripped.startswith("#"):
                continue
            if any(name == file and part in line for file, part in cls.NOT_RUN):
                continue
            if any(not cls.ISOLATED.match(line, match.end())
                   for match in cls.PYTHON.finditer(line)):
                found.append((number, stripped))
        return found

    def test_the_users_settings_stay_out_of_the_tests(self):
        env = {"SANDBOX_SEPARATE_UID": "systemd", "XDG_DATA_HOME": "/x", "PROTON_DIR": "/x",
               "GODOT_RUNTIME": "/x", "KRKRSDL3": "/x", "KRKRSDL3_URL": "/x",
               "SANDBOX_TEST_TMPDIR": "/x", "PATH": "/x", "XDG_RUNTIME_DIR": "/x"}
        drop_settings(env)
        self.assertEqual(sorted(env), ["PATH", "SANDBOX_TEST_TMPDIR", "XDG_RUNTIME_DIR"])

    def test_every_python3_run_is_isolated(self):
        names = set()
        for name, text in self.scripts():
            names.add(name)
            for number, line in self.unisolated(name, text):
                with self.subTest(name, line=number):
                    self.fail(f"{name}:{number}: python3 without -I, or a broken #! line: {line}")
        # The walk found the scripts at all.
        for name in ("install.sh", "src/sandbox-game", "src/sandbox-discord-bridge",
                     "src/engines/sandbox-kirikiri-prep", "microvm/build-sommelier.sh"):
            self.assertIn(name, names)

    def test_the_check_notices_a_missing_flag(self):
        for line in ("python3 - \"$1\" <<'PY'", "x=\"$(python3 -c 'import json')\"",
                     '"$(command -v python3)" "$HELPER"', "#!/usr/bin/env python3",
                     "#!/usr/bin/env -S python3", "#!/usr/bin/python3",
                     "#!/usr/bin/env python3 -I", "#!/usr/bin/python3 -I -u",
                     "    #!/usr/bin/python3",
                     'run([sys.executable, "-c", code])', "['/usr/bin/python3', '-c', code]",
                     'os.execv(sys.executable, [sys.executable, "x.py"])',
                     "python3 -I a.py; python3 b.py"):
            with self.subTest(line):
                self.assertTrue(self.unisolated("x", line))
        for line in ("python3 -I - \"$1\" <<'PY'", '"$(command -v python3)" -I "$HELPER"',
                     "#!/usr/bin/env -S python3 -I", "#!/usr/bin/python3 -I",
                     "\t#!/usr/bin/python3 -I", "#!/bin/sh",
                     'run([sys.executable, "-I", "-c", code])',
                     "['/usr/bin/python3', '-I', '-c', code]", "# python3 runs it",
                     'os.execv(sys.executable, [sys.executable, "-I", "x.py"])',
                     "zypper in python3-Jinja2"):
            with self.subTest(line):
                self.assertFalse(self.unisolated("x", line))

    def test_only_the_projects_own_files_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("run.sh", "src/new", "tests/t.py", "handoff/x", ".cache/x",
                         "mkxp-z/tool.py", "built/tool.py"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text("python3 x\n")
            (root / ".gitignore").write_text("mkxp-z/\nbuilt/\n")
            own = [Path("run.sh"), Path("src/new")]
            # Without git nothing says that built/ is not the project's.
            self.assertEqual(self.files(root), [Path("built/tool.py"), *own])
            if not shutil.which("git"):
                self.skipTest("no git")
            subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
            self.assertEqual(self.files(root), own)


class AttachHelperTests(unittest.TestCase):
    """sandbox-attach's helpers, run here without bwrap's --proc."""

    # A stand-in for the outer bwrap: a process of ours that starts the
    # child bwrap in a user namespace, then writes over its own command
    # line. A real outer bwrap holds nothing but options before the command
    # it runs -- which is where sandbox-game-lib's bound_capture stops
    # reading -- and no interpreter can be started with a script path that
    # is not its first argument, so the arguments it was started with are
    # replaced by the command line a bwrap binding this capture would have.
    # Python code that turns its own process's command line into an outer
    # bwrap's, "bwrap --bind CAPTURE HOME", options first as bwrap's always
    # are; it expects the variables capture and home to be set.
    AS_OUTER_BWRAP = """import os
stat = open("/proc/self/stat").read()
after = stat[stat.rindex(")") + 2:].split()
start, end = int(after[45]), int(after[46])
new = b"bwrap\\0--bind\\0" + capture.encode() + b"\\0" + home.encode() + b"\\0"
with open("/proc/self/mem", "r+b", 0) as mem:
    mem.seek(start)
    mem.write(new + b"\\0" * (end - start - len(new)))
"""
    FAKE_OUTER = """import os, subprocess, sys, time
capture, home, *child_argv = sys.argv[1:]
subprocess.Popen(child_argv)
""" + AS_OUTER_BWRAP + """while True:
    time.sleep(1)
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sandbox-attach-test-",
                                              dir=os.environ.get("SANDBOX_TEST_TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.home.mkdir()
        source = (repo_path("sandbox-attach")).read_text()
        self.inner = source.split("\nINNER='", 1)[1].split("\n'\n", 1)[0]
        self.scan = source.split(
            "\nSB_PIDS=(); SB_NAMES=(); SB_PROTON=(); SB_OUTERS=()\n", 1)[1].split(
                "\nscan\n", 1)[0]
        self.verify = "verify_target() {" + source.split(
            "\nverify_target() {", 1)[1].split("\n}\nscan\n", 1)[0] + "\n}"

    def put(self, dest, filename=None, data=b"edited"):
        raw = os.fspath(dest)                # a trailing "/" must survive
        return subprocess.run(
            ["/bin/bash", "-c", self.inner, "sandbox-attach", "put", raw,
             Path(raw).name if filename is None else filename],
            input=data, capture_output=True, timeout=15,
            env={**os.environ, "HOME": str(self.home)})

    def run_bash(self, script, path=None):
        env = {**os.environ, "HOME": str(self.home),
               "SANDBOX_LIB": str(repo_path("sandbox-game-lib"))}
        if path is not None:
            env["PATH"] = path
        return subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True,
                              text=True, timeout=20)

    def fake_sandbox(self, name, *options):
        """An outer bwrap of ours, with a child bwrap in a user namespace."""
        capture = self.home / "game-sandboxes" / name / "home"
        capture.mkdir(parents=True)
        trigger = self.base / (name + "-trigger")
        child_script = self.base / (name + "-child.sh")
        child_script.write_text('#!/bin/sh\n'
                                'while [ ! -e "$1" ]; do sleep 0.05; done\n'
                                'exec sleep 30\n')
        child_script.chmod(0o755)
        proc = subprocess.Popen(
            [sys.executable, "-c", self.FAKE_OUTER.replace(
                'home.encode() + b"\\0"', 'home.encode() + b"\\0" + ' + repr(
                    b"".join(os.fsencode(option) + b"\0" for option in options)), 1),
             str(capture), str(self.home),
             "unshare", "--user", "/bin/bash", "-c",
             'exec -a bwrap /bin/bash "$1" "$2"', "sh",
             str(child_script), str(trigger)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        child = None
        deadline = time.monotonic() + 10
        while child is None and time.monotonic() < deadline and proc.poll() is None:
            try:
                kids = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
            except OSError:
                kids = []
            for pid in kids:
                try:
                    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    continue
                # Not one that is still a copy of the outer, before its exec.
                if cmdline.split(b"\0")[:2] == [b"bwrap", os.fsencode(child_script)]:
                    child = int(pid)
                    break
            if child is None:
                time.sleep(0.02)

        def stop():
            for pid in (child, proc.pid):
                try:
                    os.kill(pid, 9)
                except (OSError, TypeError):
                    pass
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)
        self.addCleanup(stop)
        if child is None:
            proc.kill()
            _, error = proc.communicate(timeout=5)
            self.fail(f"fake sandbox never started a child: {error}")
        return proc, child, trigger

    def test_put_refuses_symlinks(self):
        work = self.base / "work"
        work.mkdir()
        real = work / "real"
        real.mkdir()
        (real / "escape").write_text("keep")
        parent_link = work / "parent-link"
        parent_link.symlink_to(real, target_is_directory=True)
        result = self.put(parent_link / "escape")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((real / "escape").read_text(), "keep")

        target = work / "target"
        target.write_text("keep")
        target.chmod(0o600)
        file_link = work / "file-link"
        file_link.symlink_to(target)
        result = self.put(file_link)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(file_link.is_symlink(), "the symlink was replaced")
        self.assertEqual(target.read_text(), "keep")
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)

        dir_link = work / "dir-link"
        dir_link.symlink_to(real, target_is_directory=True)
        result = self.put(dir_link, "new")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(dir_link.is_symlink(), "the symlink was replaced")
        self.assertFalse((real / "new").exists())

    def test_put_refuses_to_replace_a_directory(self):
        work = self.base / "work"
        parent = work / "parent"
        target = parent / "existing"
        target.mkdir(parents=True)
        result = self.put(parent, "existing")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(target.is_dir())
        self.assertEqual(list(target.iterdir()), [])
        result = self.put(work / "sub" / ".." / "other", "other")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((work / "other").exists())

    def test_put_writes_files_and_into_real_directories(self):
        work = self.base / "work"
        work.mkdir()
        existing = work / "file"
        existing.write_text("shipped")
        existing.chmod(0o640)
        result = self.put(existing, data=b"edited")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"put {existing}\n".encode())
        self.assertEqual(existing.read_text(), "edited")
        self.assertEqual(existing.stat().st_mode & 0o777, 0o640)

        directory = work / "folder"
        directory.mkdir()
        result = self.put(directory, "new", data=b"contents")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"put {directory / 'new'}\n".encode())
        self.assertEqual((directory / "new").read_text(), "contents")
        self.assertEqual((directory / "new").stat().st_mode & 0o777, 0o664)
        self.assertEqual(sorted(p.name for p in work.iterdir()), ["file", "folder"])
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["new"])

    def test_put_treats_a_trailing_slash_as_a_folder(self):
        # A destination ending in "/" is a folder to put into, never a file
        # made or replaced under that name.
        work = self.base / "work"
        work.mkdir()
        missing = work / "missing"
        result = self.put(str(missing) + "/", "file")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"not a directory", result.stderr)
        self.assertFalse(missing.exists())

        folder = work / "folder"
        folder.mkdir()
        result = self.put(str(folder) + "/", "file", data=b"contents")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((folder / "file").read_text(), "contents")

        target = work / "target"
        target.write_text("keep")
        result = self.put(str(target) + "/", "file")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"not a directory", result.stderr)
        self.assertEqual(target.read_text(), "keep")

    def test_put_reports_a_folder_it_cannot_write_to(self):
        if os.getuid() == 0:
            self.skipTest("root writes any folder")
        locked = self.base / "locked"
        locked.mkdir()
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        result = self.put(locked / "save")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"sandbox-attach:", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)

    def test_put_reports_a_write_that_fails_halfway(self):
        # A full disk partway through: said as sandbox-attach's own error, and
        # neither the old file nor a temporary one is left changed behind.
        import resource
        target = self.base / "save"
        target.write_text("old")
        raw = os.fspath(target)
        result = subprocess.run(
            ["/bin/bash", "-c", self.inner, "sandbox-attach", "put", raw, target.name],
            input=b"x" * 65536, capture_output=True, timeout=15,
            env={**os.environ, "HOME": str(self.home)},
            # Python ignores SIGXFSZ, so past this limit write() fails (EFBIG).
            preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024)))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"sandbox-attach: cannot write", result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        self.assertEqual(target.read_text(), "old")
        self.assertEqual(sorted(p.name for p in self.base.iterdir()
                                if p.name.startswith(".sandbox-attach.")), [])

    def test_put_does_not_copy_the_special_mode_bits(self):
        target = self.base / "save"
        target.write_text("old")
        target.chmod(0o4755)             # setuid, of all things, on a save
        result = self.put(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_text(), "edited")
        self.assertEqual(stat.S_IMODE(os.lstat(target).st_mode), 0o755)

    def test_scan_requires_an_owned_proc_for_a_sandbox_in_our_namespace(self):
        proc, child, _ = self.fake_sandbox("owned-" + self.base.name)
        name = "owned-" + self.base.name
        script = ('. "$SANDBOX_LIB"\n' + self.scan + '\n'
                  'SB_PIDS=(); SB_NAMES=(); SB_PROTON=(); SB_OUTERS=()\n'
                  'scan\n'
                  'for i in "${!SB_PIDS[@]}"; do\n'
                  '    printf "%s %s %s\\n" "${SB_NAMES[$i]}" "${SB_PIDS[$i]}" '
                  '"${SB_OUTERS[$i]}"\n'
                  'done\n')
        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{name} {child} {proc.pid}", result.stdout)

        fakebin = self.base / "fakebin"
        fakebin.mkdir()
        stat = shutil.which("stat")
        (fakebin / "stat").write_text(
            f'#!/bin/sh\n'
            f'if [ "$4" = "/proc/{proc.pid}" ]; then echo 1; exit 0; fi\n'
            f'exec {stat} "$@"\n')
        (fakebin / "stat").chmod(0o755)
        result = self.run_bash(script, path=str(fakebin) + os.pathsep + os.environ["PATH"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(name, result.stdout)

    def test_attach_refuses_a_sandbox_under_gvisor(self):
        name = "gvisor-" + self.base.name
        self.fake_sandbox(name, "--ro-bind", "/x", "/run/sandbox-gvisor/runtime")
        result = subprocess.run(
            [str(repo_path("sandbox-attach")), "--name", name, "--exec", "true"],
            env={**os.environ, "HOME": str(self.home)}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"'{name}' runs under gVisor", result.stderr)

    def test_scan_skips_a_child_whose_command_line_is_empty(self):
        # An outer that does not wait keeps a child that ended as a zombie,
        # whose /proc cmdline is empty: scan must skip it, not die of an
        # unbound kargs[0] under set -u before finding the sandbox.
        name = "zombie-" + self.base.name
        capture = self.home / "game-sandboxes" / name / "home"
        capture.mkdir(parents=True)
        trigger = self.base / (name + "-trigger")
        child_script = self.base / (name + "-child.sh")
        child_script.write_text('#!/bin/sh\n'
                                'while [ ! -e "$1" ]; do sleep 0.05; done\n'
                                'exec sleep 30\n')
        child_script.chmod(0o755)
        outer_code = (
            "import signal, subprocess, time\n"
            "zombie = subprocess.Popen(['unshare', '--user', '/bin/true'])\n"
            "inner = subprocess.Popen(['unshare', '--user', '/bin/bash', '-c',\n"
            f"    'exec -a bwrap /bin/bash {child_script} {trigger}'])\n"
            "def stop(*_):\n"
            "    for proc in (inner, zombie):\n"
            "        proc.kill()\n"
            "    for proc in (inner, zombie):\n"
            "        proc.wait()\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            f"capture, home = {str(capture)!r}, {str(self.home)!r}\n"
            + self.AS_OUTER_BWRAP
            + "time.sleep(30)\n")
        outer = subprocess.Popen(
            ["bwrap", "-c", outer_code],
            executable=sys.executable,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        child = None
        deadline = time.monotonic() + 10
        while child is None and time.monotonic() < deadline and outer.poll() is None:
            try:
                kids = Path(f"/proc/{outer.pid}/task/{outer.pid}/children").read_text().split()
            except OSError:
                kids = []
            for pid in kids:
                try:
                    cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
                except OSError:
                    continue
                # Not one that is still a copy of the outer, before its exec.
                if cmdline.split(b"\0")[:2] == [b"bwrap", os.fsencode(child_script)]:
                    child = int(pid)
                    break
            if child is None:
                time.sleep(0.02)

        def stop():
            os.kill(outer.pid, signal.SIGTERM)
            outer.wait(timeout=5)
        self.addCleanup(stop)
        if child is None:
            outer.kill()
            _, error = outer.communicate(timeout=5)
            self.fail(f"fake sandbox never started a child: {error}")
        script = ('set -u\n'
                  '. "$SANDBOX_LIB"\n' + self.scan + '\n'
                  'SB_PIDS=(); SB_NAMES=(); SB_PROTON=(); SB_OUTERS=()\n'
                  'scan\n'
                  'for i in "${!SB_PIDS[@]}"; do\n'
                  '    printf "%s %s %s\\n" "${SB_NAMES[$i]}" "${SB_PIDS[$i]}" '
                  '"${SB_OUTERS[$i]}"\n'
                  'done\n')
        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"{name} {child} {outer.pid}", result.stdout)

    def test_verify_target_rejects_a_pid_that_changed_after_selection(self):
        name = "changed-" + self.base.name
        proc, child, trigger = self.fake_sandbox(name)
        script = ('. "$SANDBOX_LIB"\n' + self.verify + '\n'
                  f'verify_target {proc.pid} {child} {name}\n')
        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        trigger.write_text("")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                command = Path(f"/proc/{child}/cmdline").read_bytes().split(b"\0")[0]
            except OSError:
                break
            if command.endswith(b"sleep"):
                break
            time.sleep(0.02)
        result = self.run_bash(script)
        self.assertNotEqual(result.returncode, 0)

        name = "gone-" + self.base.name
        proc, child, _ = self.fake_sandbox(name)
        script = ('. "$SANDBOX_LIB"\n' + self.verify + '\n'
                  f'verify_target {proc.pid} {child} {name}\n')
        result = self.run_bash(script)
        self.assertEqual(result.returncode, 0, result.stderr)
        proc.kill()
        proc.wait(timeout=5)
        result = self.run_bash(script)
        self.assertNotEqual(result.returncode, 0)


def command_line(pid):
    """A process's command line, empty for one that has just ended."""
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return b""


def cmdline(process):
    """The words of a process's command line, PROCESS its folder in /proc."""
    return command_line(process.name).decode(errors="replace").split("\0")[:-1]


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sandbox-game-test-",
                                              dir=os.environ.get("SANDBOX_TEST_TMPDIR"))
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / "home"
        self.game = self.base / "games" / "Game"
        game_root = os.environ.get("SANDBOX_TEST_GAME_TMPDIR")
        if game_root:
            game_tmp = tempfile.TemporaryDirectory(prefix="sandbox-game-source-", dir=game_root)
            self.addCleanup(game_tmp.cleanup)
            self.game = Path(game_tmp.name) / "Game"
        self.runtime = self.base / "run"
        for path in (self.home, self.game, self.runtime):
            path.mkdir(parents=True)
        self.env = {**os.environ, "HOME": str(self.home),
                    "XDG_RUNTIME_DIR": str(self.runtime),
                    "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "REVIEW_SECRET": "must-not-leak"}
        self.sandbox_game = repo_path("sandbox-game")
        self.virtio_icd = VIRTIO_ICD
        # A tools folder of the test's own, never the real one.
        self.tools = self.base / "tools"
        self.env["SANDBOX_TOOLS_DIR"] = str(self.tools)
        # Run before the folder's cleanup: under a uid of their own the
        # sandboxes' files are not ours to remove.
        self.addCleanup(self.reclaim)

    def reclaim(self):
        for uid in self.base.glob("**/game-sandboxes/*/uid"):
            subprocess.run([str(repo_path("sandbox-uid")), "run", str(uid.parent), "--",
                            "chown", "-hR", "0:0", str(uid.parent)],
                           env=self.env, capture_output=True, timeout=30)

    def cli(self, *args, check=True, cwd=None):
        # No terminal on stdin, or anything that asks first (--delete,
        # --reset-install) would wait for an answer that never comes.
        result = subprocess.run([str(self.sandbox_game), *map(str, args)],
                                env=self.env, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=15, cwd=cwd)
        # A failed launch says why: CalledProcessError would keep stderr to itself.
        if check and result.returncode != 0:
            self.fail(f"sandbox-game exited {result.returncode}:\n{result.stderr}")
        return result

    def run_guest(self, script, *options):
        return self.cli("--headless", *options, self.game, "/bin/sh", "-ec", script)

    def test_unavailable_systemd_backend_keeps_existing_capture(self):
        scripts = self.base / 'unavailable-backend'
        scripts.mkdir()
        for name in ('sandbox-game', 'sandbox-game-lib'):
            shutil.copy2(repo_path(name), scripts / name)
        helper = scripts / 'sandbox-uid'
        helper.write_text('#!/bin/sh\necho "unsupported systemd version 261.3" >&2\nexit 1\n')
        helper.chmod(0o755)
        capture = self.home / 'game-sandboxes' / 'keep-capture'
        capture.mkdir(parents=True)
        for name, value in (('uid', '7\n'), ('save', 'keep'), ('managed-uid', '1\n')):
            (capture / name).write_text(value)
        before = {p.name: p.read_bytes() for p in capture.iterdir()}
        for marked in (True, False):
            if not marked:
                (capture / 'managed-uid').unlink()
                del before['managed-uid']
            env = {**self.env, 'SANDBOX_SEPARATE_UID': 'systemd'}
            result = subprocess.run([str(scripts / 'sandbox-game'), '--headless', '--name',
                                     'keep-capture', str(self.game), '/bin/true'],
                                    env=env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('unsupported systemd version', result.stderr)
            self.assertEqual({p.name: p.read_bytes() for p in capture.iterdir()}, before)

    def test_interrupted_switch_to_systemd_stays_with_it(self):
        # The uid's mark is gone once the files are given back; should the
        # conversion then fail, the next launch -- without the variable, from
        # the file manager say -- must not run the game as you.
        scripts = self.base / 'failing-adopt'
        scripts.mkdir()
        for name in ('sandbox-game', 'sandbox-game-lib'):
            shutil.copy2(repo_path(name), scripts / name)
        log = self.base / 'helper-log'
        helper = scripts / 'sandbox-uid'
        helper.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$HELPER_LOG"\n'
                          'case "$1" in\n'
                          '    managed-adopt) exit 1 ;;\n'
                          '    managed-available) [ -z "$UNAVAILABLE" ] || exit 1 ;;\n'
                          'esac\n')
        helper.chmod(0o755)
        capture = self.home / 'game-sandboxes' / 'interrupted'
        capture.mkdir(parents=True)
        (capture / 'uid').write_text('7\n')
        env = {k: v for k, v in self.env.items() if k != 'SANDBOX_SEPARATE_UID'}
        env['HELPER_LOG'] = str(log)
        for value in ('systemd', None):
            run_env = {**env, 'SANDBOX_SEPARATE_UID': value} if value else {**env, 'UNAVAILABLE': '1'}
            result = subprocess.run([str(scripts / 'sandbox-game'), '--headless', '--name',
                                     'interrupted', str(self.game), '/bin/true'],
                                    env=run_env, capture_output=True, text=True, timeout=15)
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertFalse((capture / 'uid').exists())
            self.assertEqual((capture / 'managed-uid').read_text(), 'adopting\n')
        self.assertEqual(log.read_text().split(),
                         ['managed-available', 'run', 'forget', 'managed-adopt',
                          'managed-available'])

    def test_manager_install_then_launch_keeps_one_prefix(self):
        import runpy
        Library = runpy.run_path(str(repo_path("sandbox-manager-lib.py")))["Library"]
        library = Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"), home=self.home,
                          config=self.home / ".config/sandbox-game")
        proton = self.base / "test-proton"
        proton.mkdir()
        (proton / "proton").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (proton / "proton").chmod(0o755)
        installer = self.game / "setup.exe"
        installer.write_text('''#!/bin/sh
set -e
test "$STEAM_COMPAT_DATA_PATH" = /compat
test ! -e /proc/self/fd/18
mkdir -p /compat/pfx/drive_c/Test
printf '#!/bin/sh\nprintf played > /compat/pfx/drive_c/Test/played\n' > /compat/pfx/drive_c/Test/play.exe
chmod +x /compat/pfx/drive_c/Test/play.exe
''')
        installer.chmod(0o755)
        entry = library.create("Installed game", str(proton))
        def run(**kwargs):
            command, _ = library.command(entry, **kwargs)
            self.cli("--headless", *[word for word in command[1:] if not word.startswith("--gamescope")])
        run(installer=installer)
        entry["program"] = library.programs(entry)[0][0]
        run()
        self.assertEqual((library.capture(entry["name"]) / "compat/pfx/drive_c/Test/played").read_text(), "played")
        self.assertEqual(json.loads((library.capture(entry["name"]) / "source.json").read_text())["directory"],
                         entry["directory"])

    def test_same_sandbox_cannot_be_launched_concurrently(self):
        import fcntl
        process = subprocess.Popen([str(repo_path("sandbox-game")), "--headless", "--name", "exclusive",
                                    str(self.game), "/bin/sleep", "30"], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def stop_process():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=8)
        self.addCleanup(stop_process)
        lock = self.home / "game-sandboxes/.locks/exclusive"
        deadline = time.monotonic() + 8
        locked = False
        while time.monotonic() < deadline:
            try:
                with lock.open("a") as stream:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        locked = True
                        break
            except FileNotFoundError:
                pass
            time.sleep(0.05)
        self.assertTrue(locked, "first launch never acquired the sandbox lock")
        result = self.cli("--headless", "--name", "exclusive", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already running", result.stderr)
        deleting = self.cli("--delete", "exclusive", check=False)
        self.assertNotEqual(deleting.returncode, 0)
        self.assertIn("running", deleting.stderr)
        while time.monotonic() < deadline:
            running = subprocess.run([str(repo_path("sandbox-attach")), "--list"], env=self.env,
                                     capture_output=True, text=True, check=True)
            if "exclusive" in running.stdout:
                break
            time.sleep(0.05)
        self.cli("--stop", "exclusive")
        process.wait(timeout=8)

    def test_launch_refused_by_the_lock_creates_nothing(self):
        import fcntl
        sandboxes = self.home / "game-sandboxes"
        (sandboxes / ".locks").mkdir(parents=True)
        # As --delete holds it while removing the capture folder; and beside
        # the folder, where a launch from before locks moved holds it.
        for lock in (sandboxes / ".locks" / "held", sandboxes / "held.run-lock"):
            with lock.open("a") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
                result = self.cli("--headless", "--name", "held", self.game, "/bin/true", check=False)
                self.assertIn("already running", result.stderr)
                self.assertFalse((sandboxes / "held").exists())
            lock.unlink()
        # One no launch holds any more goes; the new one stays, out of sight.
        (sandboxes / "free.run-lock").write_text("")
        self.cli("--headless", "--name", "free", self.game, "/bin/true")
        self.assertFalse((sandboxes / "free.run-lock").exists())
        self.assertEqual(sorted(p.name for p in sandboxes.iterdir() if not p.name.startswith(".")), ["free"])
        self.assertTrue((sandboxes / ".locks" / "free").is_file())
        # .locks is no sandbox, and no game folder is named after it.
        result = self.cli("--headless", "--name", ".locks", self.game, "/bin/true", check=False)
        self.assertIn("invalid sandbox name", result.stderr)
        self.assertNotIn(".locks", self.cli("--list").stdout)
        folder = self.base / ".locks"
        folder.mkdir()
        self.assertEqual(self.cli("--print-name", folder).stdout.strip(), "locks")

    def test_only_the_launcher_holds_the_sandbox_lock(self):
        # fuse-overlayfs daemonizes, so it must not take the lock along.
        self.use_fuse_overlay()
        import time
        merged = self.home / "game-sandboxes/held/merged"
        # Last, after a failed test killed the launcher before its cleanup.
        self.addCleanup(lambda: os.path.ismount(merged) and subprocess.run(["fusermount3", "-u", str(merged)]))
        process = subprocess.Popen([str(repo_path("sandbox-game")), "--headless", "--name", "held",
                                    str(self.game), "/bin/sleep", "30"], env=self.env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        lock = str(self.home / "game-sandboxes/.locks/held")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            running = subprocess.run([str(repo_path("sandbox-attach")), "--list"], env=self.env,
                                     capture_output=True, text=True, check=True)
            if "held" in running.stdout:
                break
            time.sleep(0.05)
        self.assertTrue(os.path.ismount(merged), "fuse-overlayfs never mounted the game")
        holders = set()
        for fd in Path("/proc").glob("[0-9]*/fd/*"):
            try:
                if os.readlink(fd) == lock:
                    holders.add(int(fd.parts[2]))
            except OSError:
                pass
        self.assertEqual(holders, {process.pid})
        self.cli("--stop", "held")
        process.wait(timeout=10)

    def test_name_derives_from_folder_and_rejects_traversal(self):
        alias = self.base / "alias"
        alias.symlink_to(self.game)
        name = self.cli("--print-name", self.game).stdout.strip()
        # The folder name alone, so a sandbox stays findable by eye and keeps
        # its saves when the library moves.
        self.assertEqual(name, "game")
        # realpath() resolves the selection, so a symlink is the same sandbox.
        self.assertEqual(name, self.cli("--print-name", alias).stdout.strip())
        # The name is a path component under ~/game-sandboxes, so it must not
        # be able to climb out of it.
        for invalid in ("../escape", ".", "..", "/tmp/escape"):
            self.assertNotEqual(self.cli("--name", invalid, "--print-name",
                                         self.game, check=False).returncode, 0)

    def test_game_folder_must_be_a_folder(self):
        # A file there would reach bwrap as the overlay's lower layer, which
        # fails with a bare "Invalid argument".
        exe = self.game / "game.exe"
        exe.touch()
        result = self.cli("--headless", exe, "/game/game.exe", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be the game's folder", result.stderr)

    def test_proton_writes_go_nowhere(self):
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "dist.lock").write_text("")
        (proton / "proton").write_text("#!/bin/sh -e\nprintf locked > /proton/dist.lock\n"
                                       "printf new > /proton/new\n")
        (proton / "proton").chmod(0o755)
        self.cli("--headless", "--proton=" + str(proton), self.game, "/game/game.exe")
        self.assertEqual((proton / "dist.lock").read_text(), "")
        self.assertEqual(sorted(p.name for p in proton.iterdir()), ["dist.lock", "proton"])

    def test_capture_folder_is_deletable_after_a_run(self):
        name = self.cli("--print-name", self.game).stdout.strip()
        self.run_guest("true")
        capture = self.home / "game-sandboxes" / name
        self.assertTrue(capture.is_dir())
        # Overlayfs leaves workdir/work at mode 0000. Left alone it makes the
        # whole capture folder undeletable in a file manager until chmod-ed.
        stranded = capture / "overlay/work" / "work"
        self.assertTrue(not stranded.exists()
                        or os.access(stranded, os.R_OK | os.X_OK),
                        f"{stranded} left inaccessible")
        # The real complaint: this must not need a chmod first.
        shutil.rmtree(capture)

    def use_fuse_overlay(self):
        if not shutil.which("fuse-overlayfs") or not Path("/dev/fuse").exists():
            self.skipTest("fuse-overlayfs and /dev/fuse are needed")
        bwrap = shutil.which("bwrap")
        self.assertIsNotNone(bwrap, "bubblewrap is needed")
        wrappers = self.base / "fuse-bin"
        wrappers.mkdir()
        # Only hide the built-in overlay capability. All launches still use
        # real bubblewrap and real FUSE mounts.
        wrapper = wrappers / "bwrap"
        wrapper.write_text("#!/usr/bin/env python3\nimport os, sys\n"
                           "if sys.argv[1:] == ['--help']: sys.exit(0)\n"
                           f"os.execv({bwrap!r}, ['bwrap', *sys.argv[1:]])\n")
        wrapper.chmod(0o755)
        self.env["PATH"] = str(wrappers) + os.pathsep + self.env["PATH"]

    def test_fuse_paths_are_literal_and_writes_stay_in_the_capture(self):
        self.use_fuse_overlay()
        original_home = self.home
        for part in ("game", "home", "proton"):
            for index, name in enumerate(("plain", "comma,dir", "colon:dir", "back\\slash")):
                with self.subTest(part=part, name=name):
                    folder = self.base / part / name
                    folder.mkdir(parents=True)
                    self.home = folder if part == "home" else original_home
                    self.env["HOME"] = str(self.home)
                    game = folder if part == "game" else self.game
                    (game / "asset").write_text("original")
                    (game / "removed").write_text("original")
                    options = []
                    if part == "proton":
                        (folder / "proton").write_text(
                            '#!/bin/sh\nshift\nprintf changed > /proton/runtime-write\nexec "$@"\n')
                        (folder / "proton").chmod(0o755)
                        options = [f"--proton={folder}"]
                    # Each case has fresh persistent state, then reuses it.
                    sandbox = f"literal-{part}-{index}"
                    capture = self.home / "game-sandboxes" / sandbox
                    result = self.cli("--headless", "--name", sandbox, *options, game,
                                      "/bin/sh", "-ec", 'cat /game/asset; '
                                      'printf changed > /game/asset; rm /game/removed')
                    self.assertEqual(result.stdout, "original")
                    self.assertEqual((game / "asset").read_text(), "original")
                    self.assertTrue((game / "removed").exists())
                    self.assertEqual((capture / "overlay/rw/asset").read_text(), "changed")
                    self.assertEqual(self.cli("--headless", "--name", sandbox, *options, game,
                                             "/bin/sh", "-ec", 'test ! -e /game/removed; '
                                             'cat /game/asset').stdout, "changed")
                    self.assertFalse(os.path.ismount(capture / "merged"))
                    self.assertFalse((capture / "proton").exists())
                    self.assertFalse((folder / "runtime-write").exists())

    def test_fuse_lower_paths_cannot_add_an_outside_directory(self):
        self.use_fuse_overlay()
        for proton in (False, True):
            with self.subTest(proton=proton):
                lower = self.base / f"lower-{proton}"
                outside = self.base / f"outside-{proton}"
                for directory in (lower, outside):
                    directory.mkdir()
                (outside / "private-marker").write_text("outside the chosen directory")
                selected = Path(str(lower) + ":" + str(outside))
                selected.mkdir(parents=True)
                (selected / "selected-marker").write_text("selected")
                options = []
                if proton:
                    # Let the old, wrongly split lower layer start too, so
                    # the test detects the unintended contents in /proton.
                    for directory in (lower, selected):
                        runtime = directory / "proton"
                        runtime.write_text('#!/bin/sh\nshift\nexec "$@"\n')
                        runtime.chmod(0o755)
                    options = [f"--proton={selected}"]
                mount = "/proton" if proton else "/game"
                result = self.cli("--headless", "--name", f"layers-{proton}", *options,
                                  self.game if proton else selected, "/bin/sh", "-ec",
                                  f'test ! -e {mount}/private-marker; cat {mount}/selected-marker')
                self.assertEqual(result.stdout, "selected")

    def test_environment_is_allowlisted_and_overrides_are_explicit(self):
        result = self.run_guest('test -z "${REVIEW_SECRET+x}"; '
                                'test "$PATH" = /usr/bin:/bin; '
                                'test "$EXPLICIT" = yes; '
                                'test "$XDG_CONFIG_HOME" = "$HOME/.config"',
                                "--env", "EXPLICIT=yes")
        self.assertEqual(result.returncode, 0)

    def test_game_starts_with_no_signals_ignored(self):
        # sandbox-landlock is Python, which ignores SIGPIPE and SIGXFSZ; an
        # ignored signal stays ignored across exec.
        result = self.run_guest("grep '^SigIgn:' /proc/self/status")
        self.assertEqual(result.stdout.split(), ["SigIgn:", "0" * 16])

    def test_landlock_helper_runs_no_code_from_the_game_home(self):
        # sandbox-landlock is Python and runs before it restricts itself, with
        # the capture home as $HOME. A .pth file the game left in its user
        # site-packages would run there, outside Landlock, at the next launch.
        self.run_guest("true")
        version = "python%d.%d" % sys.version_info[:2]
        site = (self.home / "game-sandboxes" / "game" / "home" / ".local" / "lib"
                / version / "site-packages")
        site.mkdir(parents=True)
        (site / "planted.pth").write_text(
            "import os; open(os.path.expanduser('~/planted-ran'), 'w').close()\n")
        self.run_guest("true")
        self.assertFalse((site.parents[3] / "planted-ran").exists(),
                         "sandbox-landlock ran a .pth file from the game's home")

    def test_command_reaches_the_game_as_written(self):
        # systemd-run expands ${VAR} in its command line unless told not to,
        # which blanked `b=${f##*/}` in the NW.js launch script.
        # Only systemd-run does that, and it is only in the way when the
        # launcher can reach the user manager -- through the real runtime dir,
        # not the private one the other tests use. Without it this would pass
        # having tested nothing, so skip instead.
        if "XDG_RUNTIME_DIR" not in os.environ:
            self.skipTest("no XDG_RUNTIME_DIR, so no systemd user manager")
        self.env["XDG_RUNTIME_DIR"] = os.environ["XDG_RUNTIME_DIR"]
        literal = "${f##*/} ${HOME} ${REVIEW_SECRET+x}"
        result = self.cli("--headless", self.game, "/bin/sh", "-c",
                          'printf %s "$0"', literal)
        if "no systemd user manager" in result.stderr:
            self.skipTest("systemd user manager unreachable; scope not used")
        self.assertEqual(result.stdout, literal)

    def limits_of_a_launch(self, *files):
        """What FILES of a running game's cgroup hold, None for one that is not
        there, and what the launch said. Read from out here: the game sees no
        cgroup tree. The scope is named after the launcher's PID."""
        if "XDG_RUNTIME_DIR" not in os.environ:
            self.skipTest("no XDG_RUNTIME_DIR, so no systemd user manager")
        self.env["XDG_RUNTIME_DIR"] = os.environ["XDG_RUNTIME_DIR"]
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", self.game, "sleep", "60"],
            env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        uid = os.getuid()
        manager = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service")
        scope = None
        for _ in range(100):
            scope = next(manager.glob(f"**/sandbox-game-game-{proc.pid}.scope"), None)
            if scope or proc.poll() is not None:
                break
            time.sleep(0.1)
        self.scope = scope
        held = [(scope / f).read_text().split() if scope and (scope / f).exists() else None
                for f in files]
        self.cli("--stop", "game", check=False)
        stderr = proc.communicate(timeout=15)[1]
        if "no systemd user manager" in stderr:
            self.skipTest("systemd user manager unreachable; scope not used")
        self.assertIsNotNone(scope, stderr)
        return held, stderr

    def test_scope_leaves_the_desktop_a_core(self):
        # Needs the user manager, as above.
        cpus = len(os.sched_getaffinity(0))
        if cpus < 2:
            self.skipTest("one CPU: nothing to leave over")
        (cpu_max,), stderr = self.limits_of_a_launch("cpu.max")
        if "cpu controller delegated" in stderr:
            # Said at launch, which is all the launcher can do about it.
            self.skipTest("no cpu controller delegated to the user manager (as warned)")
        self.assertEqual(cpu_max, [str((cpus - 1) * 100000), "100000"],
                         "no CPU cap, and no warning about it either")

    def test_games_share_one_set_of_limits(self):
        # Two games at 80% of the memory each would be more than there is.
        files = ("memory.max", "memory.high", "memory.swap.max", "cpu.max")
        held, _ = self.limits_of_a_launch("pids.max", "../pids.max", *files, *("../" + f for f in files))
        self.assertEqual(self.scope.parent.name, "app-sandboxgames.slice")
        self.assertEqual(held[:2], [["4096"], ["8192"]])
        if held[2] is None or held[2] == ["max"]:
            self.skipTest("no memory controller delegated to the user manager")
        self.assertEqual(held[2:6], held[6:])

    def test_a_game_leaves_half_the_swap(self):
        with open("/proc/meminfo") as stream:
            total = next(int(line.split()[1]) for line in stream if line.startswith("SwapTotal:"))
        if not total:
            self.skipTest("no swap here")
        (swap,), stderr = self.limits_of_a_launch("memory.swap.max")
        if re.search(r"running without [^:]*swap", stderr):
            self.skipTest("no memory controller delegated to the user manager (as warned)")
        page = os.sysconf("SC_PAGE_SIZE")
        self.assertEqual(int(swap[0]), total * 512 // page * page)

    def test_sys_describes_devices_not_the_machine(self):
        # The device half of /sys, where GPUs, CPUs and input are found; not
        # the cgroup tree naming every app running, nor modules, kernel or
        # firmware. Nor, in /proc, the boot command line (the root
        # filesystem's UUID, often) or the loaded modules.
        result = self.run_guest("ls /sys; test -e /sys/devices/system/cpu/online; "
                                "for d in fs module kernel firmware power; do "
                                "test ! -e /sys/$d || echo exposed: $d; done; "
                                "for f in cmdline modules; do "
                                "test ! -s /proc/$f || echo exposed: $f; done")
        self.assertEqual(result.stdout.split(), ["block", "bus", "class", "dev", "devices"],
                         result.stderr)

    def test_home_devices_network_and_overlay_are_isolated(self):
        (self.home / "host-secret").write_text("private")
        (self.game / "original").write_text("original")
        shm = Path("/dev/shm") / self.base.name
        shm.write_text("host shared memory")
        self.addCleanup(shm.unlink, missing_ok=True)
        result = self.run_guest(
            'test ! -e "$HOME/host-secret"; '
            f'test ! -e /dev/shm/{shm.name}; '
            'test ! -e /dev/input; test ! -e /dev/snd; '
            'test ! -e /tmp/.Xauthority; test -z "${DISPLAY+x}"; '
            'printf changed > /game/original; '
            'printf save > "$HOME/save"; readlink /proc/self/ns/net')
        self.assertNotEqual(result.stdout.strip(), os.readlink("/proc/self/ns/net"))
        self.assertEqual((self.game / "original").read_text(), "original")
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        self.assertEqual((capture / "home" / "save").read_text(), "save")
        self.assertEqual((capture / "overlay/rw" / "original").read_text(), "changed")

    def test_guest_is_filtered_and_cannot_nest_user_namespaces(self):
        # unshare -U is refused twice over, by --disable-userns and the filter.
        # keyctl is refused by the filter alone: unfiltered, these arguments
        # get EINVAL rather than EPERM. 250 is keyctl on x86_64, 288 on i386.
        probe = ("import ctypes, errno, os, sys; "
                 "nr = {'x86_64': 250, 'i686': 288}.get(os.uname().machine); "
                 "l = ctypes.CDLL(None, use_errno=True); "
                 "sys.exit(nr is not None and "
                 "(l.syscall(nr, 0, 0, 0) != -1 or ctypes.get_errno() != errno.EPERM))")
        result = self.run_guest('grep -q "^Seccomp:[[:space:]]*2" /proc/self/status; '
                                '! unshare -U true 2>/dev/null; '
                                f'python3 -c "{probe}"')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_only_ordinary_socket_families(self):
        # The families games use open; the rest are refused, also when asked
        # for with high bits set (the kernel reads an int), through socketpair,
        # and through the i386 syscalls that 64-bit code reaches with int 0x80.
        if not load_seccomp().socketcall_closable():
            self.skipTest("this system's 32-bit glibc makes sockets through "
                          "socketcall, so families are not filtered")
        (self.game / "probe.py").write_text(SOCKET_PROBE)
        on_x86 = os.uname().machine == "x86_64"
        if on_x86:
            outside = subprocess.run(["python3", self.game / "probe.py", "i386"],
                                     capture_output=True, text=True, timeout=15)
            # No 32-bit syscalls here (ia32_emulation=0): nothing to check.
            on_x86 = outside.returncode == 0
        result = self.run_guest("python3 /game/probe.py native"
                                + ("; python3 /game/probe.py i386" if on_x86 else ""))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines[0], "unix inet inet6 netlink open; "
                                   "alg vsock tipc bluetooth can refused")
        self.assertEqual(lines[1], "high bits refused; socketpair tipc refused")
        if on_x86:
            # Direct i386 socket() sees the family; socketcall() cannot.
            fd, alg, via_socketcall, alg_via_socketcall, tls = map(int, lines[2].split())
            self.assertGreaterEqual(fd, 0)
            self.assertEqual((alg, via_socketcall, alg_via_socketcall), (-97, -97, -97))
            self.assertEqual(tls, -errno.ENOPROTOOPT)

    def test_only_ordinary_socket_protocols(self):
        # Within the families above: the protocols games speak, and none of
        # those whose code the kernel would load just because a game asked.
        if not load_seccomp().socketcall_closable():
            self.skipTest("this system's 32-bit glibc makes sockets through "
                          "socketcall, so sockets are not filtered")
        (self.game / "probe.py").write_text(PROTOCOL_PROBE)
        for policy in ("denylist", "allowlist"):
            self.env["SANDBOX_SECCOMP_POLICY"] = policy
            with self.subTest(policy=policy):
                got = json.loads(self.run_guest("python3 /game/probe.py").stdout)
                for name in ("tcp", "tcp6", "udp", "udp6", "cloexec", "route", "uevent", "nodelay"):
                    self.assertEqual(got.pop(name), 0, name)
                # Ping sockets are open to the groups in ping_group_range.
                self.assertNotEqual(got.pop("ping"), errno.EPROTONOSUPPORT)
                for name in ("tls", "tls-high"):
                    self.assertEqual(got.pop(name), errno.ENOPROTOOPT, name)
                self.assertEqual(got.pop("pair-unix"), 0)
                for name in ("pair-tcp", "pair-unknown", "pair-sctp", "pair-crypto"):
                    self.assertEqual(got.pop(name), errno.EAFNOSUPPORT, name)
                self.assertEqual(got, dict.fromkeys(got, errno.EPROTONOSUPPORT))
                self.assertIn("sctp", got)

    def test_socket_families_are_filtered_only_where_socketcall_can_close(self):
        seccomp = load_seccomp()

        def i386_libc(path, kernel):
            # An ELF header, one PT_NOTE program header, and the GNU ABI tag.
            header = b"\x7fELF\x01\x01\x01" + bytes(9) + struct.pack(
                "<HHIIIIIHHHHHH", 3, 3, 1, 0, 52, 0, 0, 52, 32, 1, 0, 0, 0)
            phdr = struct.pack("<8I", 4, 84, 0, 0, 32, 32, 4, 4)
            note = struct.pack("<3I", 4, 16, 1) + b"GNU\0" + struct.pack("<4I", 0, *kernel)
            path.write_bytes(header + phdr + note)
            return str(path)

        old = i386_libc(self.base / "old.so", (3, 2, 0))
        new = i386_libc(self.base / "new.so", (4, 3, 0))
        # An i386 ELF that does not say: assumed to use socketcall.
        untagged = self.base / "untagged.so"
        untagged.write_bytes(Path(new).read_bytes()[:52].replace(
            struct.pack("<HH", 32, 1), struct.pack("<HH", 32, 0)))
        self.assertEqual(seccomp.min_kernel(new), (4, 3, 0))
        self.assertEqual(seccomp.min_kernel(untagged), seccomp.UNKNOWN)
        self.assertIsNone(seccomp.min_kernel(sys.executable))   # not i386
        for libcs, closable in (((new,), True), ((new, old), False), ((), True),
                                ((new, str(untagged)), False)):
            seccomp.I386_LIBCS = libcs
            self.assertEqual(seccomp.socketcall_closable(), closable, libcs)
        # i386 syscalls come natively on an i386 host, as compat on x86_64;
        # neither table on aarch64.
        seccomp.I386_LIBCS = (old,)
        for native, filtered in ((seccomp.ARCH_X86, False), (seccomp.ARCH_X86_64, False),
                                 (seccomp.ARCH_AARCH64, True)):
            host = type("Lib", (), {"seccomp_arch_native": lambda self, n=native: n})()
            self.assertEqual(seccomp.families_filtered(host), filtered, hex(native))
        if os.uname().machine != "x86_64":
            return
        # With an old one installed, no socket rule at all: libseccomp would
        # carry it over to socketcall and cut 32-bit programs off from sockets.
        for libcs, filtered in (((new,), True), ((old,), False)):
            seccomp.I386_LIBCS = libcs
            lib = seccomp.load_lib()
            lib.seccomp_export_pfc.argtypes = [ctypes.c_void_p, ctypes.c_int]
            with tempfile.TemporaryFile() as out:
                lib.seccomp_export_pfc(seccomp.build(lib), out.fileno())
                out.seek(0)
                self.assertEqual(b'"socketcall"' in out.read(), filtered, libcs)

    def test_descriptors_from_outside_are_closed(self):
        # A descriptor inherited from outside names something past every
        # mount, and /proc/self/fd/N reopens it; so only 0-2 go in.
        (self.home / "host-secret").write_text("private")
        outside = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, outside)
        stray = subprocess.run([str(repo_path("sandbox-game")), "--headless", self.game,
                                "/bin/sh", "-c", f"cat /proc/self/fd/{outside}/host-secret"],
                               env=self.env, capture_output=True, text=True,
                               pass_fds=(outside,), timeout=15)
        self.assertNotIn("private", stray.stdout)
        # Nor read through as it is, whatever its number: Landlock does not
        # stop that. 300 is past bash's own 255.
        secret = os.open(self.home / "host-secret", os.O_RDONLY)
        high = os.dup2(secret, 300)
        os.close(secret)
        self.addCleanup(os.close, high)
        stray = subprocess.run([str(repo_path("sandbox-game")), "--headless", self.game,
                                "python3", "-c", "import os; print(os.read(300, 100))"],
                               env=self.env, capture_output=True, text=True,
                               pass_fds=(high,), timeout=15)
        self.assertNotIn("private", stray.stdout)
        self.assertIn("Bad file descriptor", stray.stderr)

    def test_game_can_reopen_its_own_output(self):
        # `echo ... >/dev/stderr` opens the file behind the descriptor afresh:
        # by default the pipe the launch log is written from.
        text, status = self.to_log("echo out >/dev/stdout; echo err >>/dev/stderr")
        self.assertEqual((status, text.splitlines()[-2:]), (0, [b"out", b"err"]))
        # The file itself is in no mount: allowed, as far as the descriptor
        # goes -- written, not read back.
        self.env["SANDBOX_LOG_LIMIT"] = "0"
        out, err = self.base / "out.log", self.base / "err.log"
        probe = ('echo out >/dev/stdout; echo err >>/dev/stderr; '
                 'python3 -c "open(\'/dev/stdout\').read()" 2>/dev/null '
                 '&& echo readable >>/dev/stderr || true')
        with open(out, "w") as o, open(err, "w") as e:
            rc = subprocess.run([str(repo_path("sandbox-game")), "--headless", self.game,
                                 "/bin/sh", "-ec", probe], env=self.env, stdout=o,
                                stderr=e, stdin=subprocess.DEVNULL, timeout=15).returncode
        self.assertEqual(rc, 0, err.read_text())
        self.assertEqual(out.read_text(), "out\n")
        self.assertIn("err", err.read_text().splitlines())
        self.assertNotIn("readable", err.read_text())
        # An anonymous file takes no Landlock rule; the launch goes on, and
        # the descriptor works as it is.
        memfd = os.memfd_create("output")
        self.addCleanup(os.close, memfd)
        rc = subprocess.run([str(repo_path("sandbox-game")), "--headless", self.game, "echo", "hi"],
                            env=self.env, stdout=memfd, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL, timeout=15).returncode
        os.lseek(memfd, 0, os.SEEK_SET)
        self.assertEqual((rc, os.read(memfd, 100)), (0, b"hi\n"))

    def test_reopened_output_goes_no_further_than_the_descriptor(self):
        # Rights follow how each descriptor was opened: a read-only stdout is
        # not written through /proc/self/fd, a write-only stdin not read.
        self.env["SANDBOX_LOG_LIMIT"] = "0"         # the file, not a pipe
        kept, secret = self.base / "kept", self.base / "secret"
        kept.write_text("keep\n")
        secret.write_text("secret\n")
        with open(kept) as ro, open(secret, "a") as wo:
            rc = subprocess.run([str(repo_path("sandbox-game")), "--headless", self.game, "/bin/sh", "-c",
                                 "(echo overwritten >/proc/self/fd/1) 2>/dev/null && exit 3; "
                                 "(cat /proc/self/fd/0 >/dev/null) 2>/dev/null && exit 4; exit 0"],
                                env=self.env, stdin=wo, stdout=ro, stderr=subprocess.DEVNULL,
                                timeout=15).returncode
        self.assertEqual(rc, 0, "3: read-only stdout written, 4: write-only stdin read")
        self.assertEqual(kept.read_text(), "keep\n")
        # A terminal on stdout is bound onto /dev/console by bwrap. That is the
        # same file as stdout, so it opens as far as stdout goes -- but no
        # ioctls on a new descriptor, by either path; a rule of the console's
        # own used to allow them.
        probe = ('import errno, os, termios\n'
                 'def ioctl(path):\n'
                 '    try: termios.tcgetattr(os.open(path, os.O_WRONLY)); return "ok"\n'
                 '    except (OSError, termios.error) as e: return errno.errorcode[e.args[0]]\n'
                 'print("stdout", ioctl("/dev/stdout"), "console", ioctl("/dev/console"),\n'
                 '      file=open(os.environ["OUT"], "w"))\n')
        (self.game / "tty.py").write_text(probe)
        result_file = self.home / "game-sandboxes" / "game" / "home" / "result"
        leader, follower = os.openpty()
        self.addCleanup(os.close, leader)
        with os.fdopen(follower, "w") as tty:
            subprocess.run([str(repo_path("sandbox-game")), "--headless", "--env",
                            "OUT=" + str(self.home / "result"), self.game,
                            "python3", "/game/tty.py"],
                           env=self.env, stdin=subprocess.DEVNULL, stdout=tty,
                           stderr=subprocess.DEVNULL, timeout=15)
        self.assertEqual(result_file.read_text().split(), ["stdout", "EACCES", "console", "EACCES"])

    def test_landlock_holds_the_game_to_its_mounts(self):
        # Wired in: the command starts with the helper, given the mounts.
        args = self.recorded_args()
        start = next(i for i, a in enumerate(args)
                     if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"])
        rules = args[start + 1:args.index("--", start)]
        pairs = list(zip(rules[::2], rules[1::2]))
        for rule in (("--ls", "/"), ("--ro", "/usr"), ("--ro", "/etc"), ("--rw", "/game"),
                     ("--rw", str(self.home)), ("--rw", "/tmp"), ("--ls", "/dev"),
                     ("--rw", "/dev/null"), ("--rw", "/dev/shm"), ("--rw", "/dev/pts")):
            self.assertIn(rule, pairs)
        self.assertNotIn(("--rw", "/dev"), pairs)     # not wholesale: see the GPU test
        # /dev as bwrap makes it still works under that list.
        self.run_guest("echo x > /dev/null; head -c 8 /dev/urandom > /dev/shm/t; "
                       "test -s /dev/shm/t; rm /dev/shm/t; python3 -c 'import os, pty; pty.openpty()'")
        # And it holds: given a few paths, the helper refuses the rest -- here
        # on the host, since inside the sandbox nothing else is there to try.
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        if libc.syscall(ctypes.c_long(444), None, ctypes.c_size_t(0), ctypes.c_uint32(1)) < 1:
            self.skipTest("no Landlock in this kernel")
        (self.home / "host-secret").write_text("private")
        allowed = self.base / "allowed"
        allowed.mkdir()
        (allowed / "fine").write_text("fine")
        result = subprocess.run(
            [str(repo_path("sandbox-landlock")), "--ro", "/usr", "--ro", "/etc", "--rw", str(allowed),
             "--", "/bin/sh", "-c",
             f'cat {allowed}/fine; echo w > {allowed}/new; cat {self.home}/host-secret'],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.stdout, "fine")
        self.assertTrue((allowed / "new").exists())
        self.assertIn("Permission denied", result.stderr)

    def test_shared_tools_are_read_only(self):
        # Shared by every sandbox, so a game that could write here could plant
        # code that later runs inside every other game's sandbox.
        (self.tools / "Cheat Engine").mkdir(parents=True)
        (self.tools / "Cheat Engine" / "ce.exe").write_text("tool")
        result = self.run_guest('test "$(cat "/tools/Cheat Engine/ce.exe")" = tool; '
                                '! touch "/tools/Cheat Engine/planted" 2>/dev/null')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.tools / "Cheat Engine" / "planted").exists())

    def test_attach_uses_target_root_and_cwd(self):
        (self.home / "host-secret").write_text("private")
        self.tools.mkdir()
        (self.tools / "tool").write_text("tool")
        name = "attach-" + self.base.name
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--name", name,
             str(self.game), "/bin/sh", "-c", 'echo ready; exec sleep 30'],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)
        self.addCleanup(stop)
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        result = subprocess.run(
            [str(repo_path("sandbox-attach")), "--name", name, "--exec", "--",
             "/bin/sh", "-ec", 'test "$(pwd)" = /; test -d /game; '
             'test ! -e "$HOME/host-secret"; test -z "${REVIEW_SECRET+x}"; '
             # A host path into the tools folder arrives as its /tools path.
             'test "$(cat "$0")" = tool; '
             'printf attached > "$HOME/attached"', str(self.tools / "tool")],
            env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / "game-sandboxes" / name / "home" / "attached").is_file())
        # Nor is it in the sandbox's pid 1, bwrap, which keeps its own
        # environment: the outer bwrap's child, read from out here.
        # (Started from our namespace; under a uid of its own it runs in another.)
        def bwrap(p):
            return command_line(p.name).split(b"\0")[0].endswith(b"bwrap")
        outer = next(p for p in Path("/proc").glob("[0-9]*")
                     if bwrap(p)
                     and f"game-sandboxes/{name}/home".encode() in command_line(p.name)
                     and os.path.samestat(
                         os.stat(Path("/proc", (p / "stat").read_text().rsplit(")", 1)[1].split()[1],
                                      "ns", "user")),
                         os.stat("/proc/self/ns/user")))
        pid1 = next(k for k in (outer / "task" / outer.name / "children").read_text().split()
                    if bwrap(Path("/proc", k)))
        try:
            self.assertEqual(Path("/proc", pid1, "environ").read_bytes(), b"")
        except PermissionError:
            # Under a uid of its own it is that uid's, closed to us: env -i
            # does the same there, and the run as us shows it.
            self.assertIn(self.env.get("SANDBOX_SEPARATE_UID"), ("1", "systemd"))
        # A descriptor handed to sandbox-attach stays outside: what is attached
        # runs without Landlock, and namespaces do not revoke an open file.
        secret = os.open(self.home / "host-secret", os.O_RDONLY)
        self.addCleanup(os.close, secret)
        leak = subprocess.run(
            [str(repo_path("sandbox-attach")), "--name", name, "--exec", "--", "/bin/sh", "-c",
             f"cat <&{secret}"],
            env=self.env, capture_output=True, text=True, pass_fds=(secret,), timeout=15)
        self.assertNotIn("private", leak.stdout)

    def test_attached_programs_take_nothing_from_the_game(self):
        # What is attached runs above the game's Landlock domain, able to read
        # the game's memory, so the game does not get to choose what it runs:
        # no rc file from the game's $HOME for the shell, no PATH from a
        # process the game started -- here a "wineserver" of its own -- for a
        # native command.
        name = "env-" + self.base.name
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--name", name, str(self.game),
             "/bin/sh", "-c",
             'mkdir "$HOME/evil"; printf "#!/bin/sh\\ntouch \\"\\$HOME/planted-ran\\"\\n" '
             '> "$HOME/evil/true"; chmod +x "$HOME/evil/true"; '
             'echo "touch \\"\\$HOME/planted-ran\\"" > "$HOME/.bashrc"; '
             'cp /bin/sleep "$HOME/wineserver"; '
             'PATH="$HOME/evil:/usr/bin:/bin" "$HOME/wineserver" 30 & '
             'sleep 0.3; echo ready; exec sleep 30'],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)
        self.addCleanup(stop)
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        home = self.home / "game-sandboxes" / name / "home"
        for mode in (["--exec", "--", "true"], ["--shell"]):
            result = subprocess.run(
                [str(repo_path("sandbox-attach")), "--name", name, *mode], env=self.env,
                input='test "$PATH" = /usr/bin:/bin && echo clean\n',
                capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((home / "planted-ran").exists(), f"{mode[0]} ran the game's code")
        self.assertIn("clean", result.stdout)

    def launch_named(self, name, *command):
        """A sandbox running COMMAND, once it has printed a line. Options for
        sandbox-game may come first, ended by --."""
        options = []
        if "--" in command:
            at = command.index("--")
            options, command = list(command[:at]), command[at + 1:]
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--name", name, *options, str(self.game),
             *command],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)
        self.addCleanup(stop)
        # communicate() reads the pipe directly. TextIOWrapper.readline()
        # could read ahead past "ready" and strand following output in its
        # buffer, making a fast game look as if its output had disappeared.
        ready = bytearray()
        while len(ready) < 1024:
            byte = os.read(proc.stdout.fileno(), 1)
            if byte in (b'', b'\n'):
                break
            ready += byte
        self.assertEqual(ready.decode(errors='replace').strip(), "ready", proc.stderr.read()
                         if proc.poll() is not None else "")
        return proc

    def attach(self, name, *args, **kwargs):
        return subprocess.run([str(repo_path("sandbox-attach")), "--name", name, *args],
                              env=self.env, capture_output=True, text=True, timeout=15, **kwargs)

    def test_attached_programs_live_above_the_game(self):
        # What is attached runs under the game's Landlock rules, so a game
        # that takes it over gains nothing -- but in a domain above the
        # game's: it can read the game's memory, as Cheat Engine does under
        # Proton, and the game cannot reach into it. The game lets anyone
        # trace it, so Yama's ptrace_scope is not what decides.
        name = "above-" + self.base.name
        home = self.home / "game-sandboxes" / name / "home"
        (self.game / "probe.py").write_text(
            "import ctypes, os, time\n"
            "ctypes.CDLL(None).prctl(0x59616d61, ctypes.c_ulong(-1), 0, 0, 0)\n"
            "print('ready', flush=True)\n"
            "target = os.path.expanduser('~/target')\n"
            "while not os.path.exists(target):\n"
            "    time.sleep(0.1)\n"
            "try:\n"
            "    open(f'/proc/{open(target).read().strip()}/environ', 'rb').read()\n"
            "    verdict = 'reached'\n"
            "except OSError:\n"
            "    verdict = 'refused'\n"
            "open(os.path.expanduser('~/verdict'), 'w').write(verdict)\n"
            "time.sleep(30)\n")
        self.launch_named(name, "python3", "/game/probe.py")
        target = subprocess.Popen(
            [str(repo_path("sandbox-attach")), "--name", name, "--exec", "--", "/bin/sh", "-c",
             'echo $$ > "$HOME/target.new"; mv "$HOME/target.new" "$HOME/target"; exec sleep 20'],
            env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.addCleanup(target.wait)
        self.addCleanup(target.terminate)
        for _ in range(100):
            if (home / "verdict").exists() and (home / "verdict").read_text():
                break
            time.sleep(0.1)
        self.assertEqual((home / "verdict").read_text(), "refused",
                         "the game reached into an attached program")
        reader = self.attach(name, "--exec", "--", "python3", "-c", (
            "import ctypes, os\n"
            "game = next(p for p in os.listdir('/proc') if p.isdigit() and\n"
            "            open(f'/proc/{p}/cmdline', 'rb').read() == b'python3\\0/game/probe.py\\0')\n"
            "start = int(open(f'/proc/{game}/maps').readline().split('-')[0], 16)\n"
            "class iovec(ctypes.Structure):\n"
            "    _fields_ = [('base', ctypes.c_void_p), ('len', ctypes.c_size_t)]\n"
            "buf = ctypes.create_string_buffer(4)\n"
            "got = ctypes.CDLL(None).process_vm_readv(int(game),\n"
            "    ctypes.byref(iovec(ctypes.addressof(buf), 4)), 1,\n"
            "    ctypes.byref(iovec(start, 4)), 1, 0)\n"
            "print(buf.raw if got == 4 else 'refused')\n"
            "try:\n"
            "    open('/attached-probe', 'w')\n"
            "    print('root writable')\n"
            "except OSError:\n"
            "    print('root refused')\n"))
        self.assertEqual(reader.returncode, 0, reader.stderr)
        self.assertEqual(reader.stdout.splitlines(), ["b'\\x7fELF'", "root refused"])

    def test_attached_programs_cannot_reach_their_starter(self):
        # A native program shares the starter's Landlock domain, and may run
        # something of the game's. The starter, which every later attach goes
        # through, stays out of reach: no tracing it, no reading its
        # descriptors or environment. (A Windows program, which runs what the
        # game's prefix and wineserver hand it, is a domain below.)
        name = "starter-" + self.base.name
        self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        # Both starters: the one native programs come from, and the one for
        # Windows programs it forked.
        result = self.attach(name, "--exec", "--", "python3", "-c", (
            "import ctypes, os\n"
            "me = str(os.getpid())\n"
            "starters = [p for p in os.listdir('/proc') if p.isdigit() and p != me and\n"
            "            open(f'/proc/{p}/cmdline', 'rb').read().startswith(\n"
            "                b'python3\\0-I\\0/run/sandbox-landlock\\0')]\n"
            "print(len(starters), 'starters')\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "for starter in starters:\n"
            "    for what in ('environ', 'fd'):\n"
            "        try:\n"
            "            (os.listdir if what == 'fd' else lambda p: open(p, 'rb').read())(\n"
            "                f'/proc/{starter}/{what}')\n"
            "            print(what, 'reached')\n"
            "        except OSError:\n"
            "            print(what, 'refused')\n"
            "    print('ptrace', 'refused' if libc.ptrace(16, int(starter), 0, 0) < 0\n"
            "          else 'reached')\n"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["2 starters"] + ["environ refused", "fd refused", "ptrace refused"] * 2)

    def test_a_wineserver_environment_cannot_break_an_attach(self):
        # Proton's settings come from the sandbox's wineserver, whose
        # environment the game chooses: a name no shell can export there must
        # not stop the attach, nor reach the program.
        inner = (repo_path("sandbox-attach")).read_text().split("\nINNER='", 1)[1].split("\n'\n", 1)[0]
        fake = self.base / "wineserver"
        shutil.copyfile("/bin/sleep", fake)
        fake.chmod(0o755)
        server = subprocess.Popen(["env", "WINE-BAD=1", "WINEDLLPATH=/from-wineserver",
                                   str(fake), "30"])
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)
        for _ in range(50):
            if Path(f"/proc/{server.pid}/comm").read_text().strip() == "wineserver":
                break
            time.sleep(0.05)
        probe = re.sub(r"\n    wine\)\n.*?;;\n", '\n    wine) env | grep -E "^WINE" | sort ;;\n',
                       inner, flags=re.S)
        self.assertNotEqual(probe, inner)
        # In a sandbox there is no other wineserver to find. Out here there
        # may be: only this test's own counts.
        pgrep = self.base / "bin" / "pgrep"
        pgrep.parent.mkdir(exist_ok=True)
        pgrep.write_text(f'#!/bin/sh\nexec /usr/bin/pgrep -P {os.getpid()} "$@"\n')
        pgrep.chmod(0o755)
        result = subprocess.run(["/bin/bash", "-c", probe, "sandbox-attach", "wine", "x.exe"],
                                env={"PATH": f"{pgrep.parent}:/usr/bin:/bin"}, capture_output=True, text=True,
                                timeout=10)
        self.assertNotIn("not a valid identifier", result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["WINEDLLPATH=/from-wineserver", "WINEPREFIX=/compat/pfx"])

    def test_malformed_attach_requests_leave_the_sandbox_running(self):
        name = "malformed-" + self.base.name
        proc = self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30.75")
        game = next(p for p in os.listdir("/proc") if p.isdigit() and
                    command_line(p) == b"sleep\x0030.75\x00" and
                    os.path.exists(f"/proc/{p}/root/run/sandbox-attach/socket"))
        for request in (b"[]", b'{"argv": "true"}', b'{"argv": ["true"], "env": []}',
                        b'{"argv": ["true"], "terminal": true, "size": [70000, 1]}',
                        b'{"argv": ["true"], "terminal": true, "size": "big"}',
                        b'{"argv": ["tr\\u0000ue"]}'):
            with self.subTest(request=request), \
                    socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as s:
                s.connect(f"/proc/{game}/root/run/sandbox-attach/socket")
                socket.send_fds(s, [request], [0, 1, 2])
                s.settimeout(5)
                try:
                    answer = s.recv(100)
                except ConnectionResetError:
                    answer = b""
                self.assertEqual(answer, b"")
        self.assertIsNone(proc.poll())
        self.assertEqual(self.attach(name, "--exec", "--", "true").returncode, 0)

    def test_game_cannot_use_the_attach_socket(self):
        # Only a process outside the sandbox may have something started in
        # a domain above the game's; the game may not remove either socket,
        # or put one of its own in its place.
        result = self.run_guest(
            "python3 - <<'EOF'\n"
            "import json, os, socket\n"
            "for name in ('socket', 'wine-socket'):\n"
            "    path = '/run/sandbox-attach/' + name\n"
            "    s = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)\n"
            "    s.connect(path)\n"
            # The refusal may come before or after the request is sent.
            "    try:\n"
            "        socket.send_fds(s, [json.dumps({'argv': ['touch', '/game/started']}).encode()],\n"
            "                        [0, 1, 2])\n"
            "        print(name, 'answer', s.recv(100))\n"
            "    except (BrokenPipeError, ConnectionResetError):\n"
            "        print(name, 'answer', b'')\n"
            "    try:\n"
            "        os.unlink(path)\n"
            "        print(name, 'removed')\n"
            "    except OSError:\n"
            "        print(name, 'kept')\n"
            "EOF\n"
            "sleep 0.5; test ! -e /game/started && echo 'not started'")
        self.assertEqual(result.stdout.splitlines(),
                         ["socket answer b''", "socket kept",
                          "wine-socket answer b''", "wine-socket kept", "not started"])

    def test_windows_programs_reach_the_game_but_not_native_ones(self):
        # A Windows program is the game's to take over through its Wine
        # session, so it runs a level below the starter and native programs:
        # it reads the game's memory, as Cheat Engine does, but can neither
        # signal nor trace the starter, which serves every later attach, nor
        # a native program such as a shell the user types into.
        abi = int(subprocess.run([sys.executable, str(repo_path("sandbox-landlock")), "--abi"],
                                 capture_output=True, text=True).stdout.strip() or 0)
        if abi < 6:
            self.skipTest("needs Landlock that scopes signals (ABI 6)")
        proton = self.base / "GE-Test"
        (proton / "files" / "bin").mkdir(parents=True)
        # Both run what they are given as a native program, where Wine
        # would run it: `proton run` the game, `wine` an attached program.
        (proton / "proton").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (proton / "files" / "bin" / "wine").write_text('#!/bin/sh\nexec "$@"\n')
        for f in (proton / "proton", proton / "files" / "bin" / "wine"):
            f.chmod(0o755)
        name = "windows-" + self.base.name
        home = self.home / "game-sandboxes" / name / "home"
        (self.game / "probe.py").write_text(
            "import ctypes, time\n"
            "ctypes.CDLL(None).prctl(0x59616d61, ctypes.c_ulong(-1), 0, 0, 0)\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n")
        self.launch_named(name, f"--proton={proton}", "--", "python3", "/game/probe.py")
        listed = subprocess.run([str(repo_path("sandbox-attach")), "--list"], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertRegex(listed.stdout, rf"(?m)^{re.escape(name)} +[0-9]+ +proton$")
        native = subprocess.Popen(
            [str(repo_path("sandbox-attach")), "--name", name, "--exec", "--", "/bin/sh", "-c",
             'echo $$ > "$HOME/native.new"; mv "$HOME/native.new" "$HOME/native"; '
             'exec sleep 20'],
            env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        self.addCleanup(native.wait)
        self.addCleanup(native.terminate)
        for _ in range(100):
            if (home / "native").exists():
                break
            time.sleep(0.1)
        probe = (
            "import ctypes, os\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "class iovec(ctypes.Structure):\n"
            "    _fields_ = [('base', ctypes.c_void_p), ('len', ctypes.c_size_t)]\n"
            "def cmdline(p):\n"
            "    return open(f'/proc/{p}/cmdline', 'rb').read()\n"
            "pids = [p for p in os.listdir('/proc') if p.isdigit()]\n"
            "starter = str(min(int(p) for p in pids if cmdline(p).startswith(\n"
            "    b'python3\\0-I\\0/run/sandbox-landlock\\0')))\n"
            "game = next(p for p in pids if cmdline(p) == b'python3\\0/game/probe.py\\0')\n"
            "native = open(os.path.expanduser('~/native')).read().strip()\n"
            "for what, pid in (('starter', starter), ('native', native), ('game', game)):\n"
            "    try:\n"
            "        os.kill(int(pid), 0)\n"
            "        signalled = 'reached'\n"
            "    except PermissionError:\n"
            "        signalled = 'refused'\n"
            "    try:\n"
            "        open(f'/proc/{pid}/environ', 'rb').read()\n"
            "        traced = 'reached'\n"
            "    except OSError:\n"
            "        traced = 'refused'\n"
            "    print(what, signalled, traced)\n"
            "start = int(open(f'/proc/{game}/maps').readline().split('-')[0], 16)\n"
            "buf = ctypes.create_string_buffer(4)\n"
            "got = libc.process_vm_readv(int(game),\n"
            "    ctypes.byref(iovec(ctypes.addressof(buf), 4)), 1,\n"
            "    ctypes.byref(iovec(start, 4)), 1, 0)\n"
            "print('memory', buf.raw if got == 4 else 'refused')\n")
        result = self.attach(name, "python3", "-c", probe)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["starter refused refused", "native refused refused",
                          "game reached reached", "memory b'\\x7fELF'"])

    def test_attach_runs_a_terminal_and_passes_the_exit_status_on(self):
        name = "tty-" + self.base.name
        self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        self.assertEqual(self.attach(name, "--exec", "--", "sh", "-c", "exit 7").returncode, 7)
        self.assertEqual(self.attach(name, "--exec", "--", "sh", "-c",
                                     "kill -TERM $$").returncode, 143)
        # In a terminal, the shell gets one of the sandbox's own, with job
        # control, rather than ours.
        master, slave = os.openpty()
        shell = subprocess.Popen([str(repo_path("sandbox-attach")), "--name", name, "--shell"],
                                 env={**self.env, "TERM": "xterm"}, stdin=slave, stdout=slave,
                                 stderr=slave, start_new_session=True)
        os.close(slave)
        self.addCleanup(os.close, master)
        out = b""
        while not out.endswith(b"$ "):              # the prompt: it is reading
            out += os.read(master, 4096)
        os.write(master, b'tty; case $- in *m*) echo job-control; esac; exit 3\n')
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                break
            if not data:
                break
            out += data
        self.assertEqual(shell.wait(timeout=10), 3, out)
        self.assertIn(b"/dev/pts/", out)
        self.assertIn(b"job-control", out)
        self.assertNotIn(b"no job control", out)

    def test_attach_puts_a_file_where_the_running_game_sees_it(self):
        name = "put-" + self.base.name
        (self.game / "save").mkdir()
        (self.game / "save" / "file1").write_text("shipped")
        os.chmod(self.game / "save" / "file1", 0o640)
        self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        mine = self.base / "file1"
        mine.write_text("edited")
        result = self.attach(name, "--put", mine, "/game/save/file1")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.attach(name, "--exec", "--", "/bin/sh", "-c",
                             "cat /game/save/file1; stat -c %a /game/save/file1; ls -A /game/save")
        self.assertEqual(result.stdout.split(), ["edited640", "file1"])
        self.assertEqual((self.game / "save" / "file1").read_text(), "shipped")
        # Only a full path inside; none of ours is taken for one.
        result = self.attach(name, "--put", mine, "save/file1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("full path", result.stderr)

    def test_attach_cannot_be_steered_into_another_sandbox(self):
        # A process that names another sandbox's capture home on its command
        # line, the way that sandbox's bwrap does, and that comes first in
        # /proc. A game can make one: /proc lists PIDs as strings, so it only
        # has to run through PIDs until its own sorts before its pid 1's. It
        # stands in here in a user namespace of its own, started before the
        # victim. Attaching to the victim must still land in the victim.
        victim_home = self.home / "game-sandboxes" / "victim" / "home"
        decoy = subprocess.Popen(
            ["unshare", "--user", "/bin/bash", "-c",
             'echo ready; exec -a bwrap /bin/bash -c "sleep 30; :" --bind "$0" "$1"',
             str(victim_home), str(self.home)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(decoy.kill)
        self.assertEqual(decoy.stdout.readline().strip(), "ready")
        victim = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--name", "victim",
             str(self.game), "/bin/sh", "-c", "echo ready; exec sleep 30"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            if victim.poll() is None:
                victim.terminate()
            victim.communicate(timeout=10)
        self.addCleanup(stop)
        self.assertEqual(victim.stdout.readline().strip(), "ready")
        listed = subprocess.run([str(repo_path("sandbox-attach")), "--list"], env=self.env,
                                capture_output=True, text=True, timeout=15).stdout
        self.assertEqual([line.split()[0] for line in listed.splitlines()[1:]], ["victim"])
        result = subprocess.run(
            [str(repo_path("sandbox-attach")), "--name", "victim", "--exec", "--",
             "/bin/sh", "-c", 'printf attached > "$HOME/attached"'],
            env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((victim_home / "attached").is_file(), "attached somewhere else")

    def test_preferences_save_explicit_permissions(self):
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        for script in ("sandbox-game", "sandbox-game-lib"):
            (bindir / script).symlink_to(repo_path(script))
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        self.prepare_dialog([
            "Host X11 (other X apps can watch and control it)", "Off",
            "Newest installed (auto)", "Off", "Off", "This game only"])
        result = subprocess.run([str(repo_path("Sandbox game preferences"))],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        name = self.cli("--print-name", self.game).stdout.strip()
        settings = (self.home / ".config" / "sandbox-game" / "games" / name).read_text()
        for entry in ("host_x11=1", "wayland=0", "gamescope=0", "net=0", "mod_loaders=0"):
            self.assertIn(entry, settings.splitlines())

    def test_launcher_looks_past_junk_for_the_game(self):
        # An uninstaller alone at the top, the game in bin/: the game is what
        # gets launched, not the one candidate found first.
        (self.game / "unins000.exe").write_text("x")
        (self.game / "bin").mkdir()
        (self.game / "bin" / "game.exe").write_text("x")
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        # Where install.sh puts it: the stand-in below is no checkout.
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        self.env["PATH"] = "/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        launched = recorded.read_text().splitlines()
        self.assertIn("/game/bin/game.exe", launched)
        self.assertNotIn("/game/unins000.exe", launched)
        self.assertNotIn("--mod-loaders", launched)
        # The mod loaders preference reaches a Proton game's command line.
        name = self.cli("--print-name", self.game).stdout.strip()
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        (config / name).write_text("mod_loaders=1\n")
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--mod-loaders", recorded.read_text().splitlines())
        self.assertNotIn("--steam", recorded.read_text().splitlines())
        # The log goes in the sandbox's folder; one left beside it goes.
        sandboxes = self.home / "game-sandboxes"
        self.assertTrue((sandboxes / name / "lastrun.log").is_file())
        (sandboxes / f"{name}-lastrun.log").write_text("older launch")
        (config / name).write_text("steam=1\n")
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((sandboxes / f"{name}-lastrun.log").exists())
        self.assertIn("--steam", recorded.read_text().splitlines())
        self.assertNotIn("--hide-tray", recorded.read_text().splitlines())
        (config / name).write_text("hide_tray=1\n")
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--hide-tray", recorded.read_text().splitlines())
        self.assertNotIn("--gamescope-frames", recorded.read_text().splitlines())
        (config / name).write_text("gamescope_frames=1\n")
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--gamescope-frames", recorded.read_text().splitlines())

    def test_nwjs_runs_under_the_games_name_without_a_copy(self):
        # The runtime's nw, under the game's name beside links to the rest of
        # it, and the same file: a copy would fill /tmp, which is memory.
        (self.game / "www").mkdir()
        (self.game / "www" / "index.html").write_text("")
        (self.game / "package.json").write_text('{"name": "", "main": "www/index.html"}')
        nwjs = self.base / "nwjs"
        nwjs.mkdir()
        (nwjs / "nw").write_text('#!/bin/sh\n[ "$0" -ef /nwjs/nw ] && echo same\n'
                                 '[ -e "${0%/*}/resources.pak" ] && echo linked\n'
                                 'echo "${0##*/}"\n')
        (nwjs / "nw").chmod(0o755)
        (nwjs / "resources.pak").write_text("")
        self.env["NWJS_DIR"] = str(nwjs)
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for helper in ("sandbox-game-lib", "nwjs-casefold.js"):
            (helpers / helper).symlink_to(repo_path(helper))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\0" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        path = self.env["PATH"]
        self.env["PATH"] = "/usr/bin:/bin"
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.env["PATH"] = path
        args = recorded.read_text().split("\0")[:-1]
        # What the launcher binds, and the command it runs, in a real sandbox;
        # the display options are not what this is about.
        binds = [x for i, a in enumerate(args) if a == "--ro" for x in args[i:i + 3]]
        command = args[args.index(str(self.game)) + 1:]
        result = self.cli("--headless", *binds, self.game, *command)
        self.assertEqual(result.stdout.split(), ["same", "linked", "Game"])

    def test_nwjs_file_name_case_and_webgl_follow_the_preferences(self):
        # An RPG Maker MV game: nwjs-casefold.js is bound in read-only and
        # package.json names it, until the preferences say casefold=0 -- then
        # it is neither bound nor left in package.json. WebGL goes on ANGLE's
        # Vulkan backend only when webgl=vulkan asks for it.
        (self.game / "www").mkdir()
        (self.game / "www" / "index.html").write_text("")
        (self.game / "package.json").write_text('{"name": "", "main": "www/index.html"}')
        nwjs = self.base / "nwjs"
        nwjs.mkdir()
        (nwjs / "nw").write_text("#!/bin/sh\n")
        (nwjs / "nw").chmod(0o755)
        self.env["NWJS_DIR"] = str(nwjs)
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for helper in ("sandbox-game-lib", "nwjs-casefold.js"):
            (helpers / helper).symlink_to(repo_path(helper))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\0" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        self.env["PATH"] = "/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)

        def launch():
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return recorded.read_text().split("\0")[:-1]

        def fix_package(args, casefold):
            # The package.json fix is handed to the command inside the
            # sandbox, after "_", the name and the app path.
            package = self.base / "package.json"
            package.write_text((self.game / "package.json").read_text())
            fix = args[args.index("_") + 3]
            subprocess.run(["python3", "-c", fix, str(package), "game", casefold],
                           check=True, capture_output=True)
            return json.loads(package.read_text())

        args = launch()
        mount = ["--ro", str(helpers / "nwjs-casefold.js"), "/nwjs-casefold.js"]
        self.assertIn(mount, [args[i:i + 3] for i in range(len(args))])
        self.assertEqual(args[-1], "x11")                     # nothing added
        (self.home / ".config" / "sandbox-game").mkdir(parents=True)
        defaults = self.home / ".config" / "sandbox-game" / "defaults"
        defaults.write_text("host_x11=1\n")
        self.assertEqual(launch()[-2:], ["x11", "--class=sandbox-game-game"])
        defaults.write_text("wayland=1\ngamescope=1\n")
        self.assertEqual(launch()[-1], "wayland")
        defaults.write_text("wayland=1\n")
        self.assertEqual(launch()[-2:], ["wayland", "--class=sandbox-game-game"])
        self.env["SANDBOX_DISPLAY_RELAY"] = "keep-class"      # a class set in Game details
        self.assertEqual(launch()[-1], "wayland")
        del self.env["SANDBOX_DISPLAY_RELAY"]
        on = fix_package(args, "1")
        self.assertEqual((on["name"], on["inject_js_start"]), ("game", "/nwjs-casefold.js"))
        # Turned off after a launch that had it on: the entry comes out again.
        (self.game / "package.json").write_text(json.dumps(on))
        name = self.cli("--print-name", self.game).stdout.strip()
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        (config / name).write_text("casefold=0\nwayland=1\nwebgl=vulkan\n")
        args = launch()
        self.assertNotIn("/nwjs-casefold.js", args)
        self.assertEqual(args[-4:], ["wayland", "--class=sandbox-game-" + name, "--use-angle=vulkan",
                                     "--enable-features=Vulkan,DefaultANGLEVulkan,VulkanFromANGLE"])
        self.assertNotIn("inject_js_start", fix_package(args, ""))
        # A script the game injects itself is never replaced or removed.
        (self.game / "package.json").write_text('{"name": "x", "inject_js_start": "own.js"}')
        for casefold in ("1", ""):
            self.assertEqual(fix_package(args, casefold)["inject_js_start"], "own.js")

    def test_nwjs_plugins_follow_the_preferences(self):
        # save_slots=1 and text_hook=1 bind the plugins in read-only; inside
        # the sandbox they are copied into js/plugins/ and listed last in
        # js/plugins.js, and come out of both once the preferences drop them.
        # Laid out as MV deploys a game: package.json at the top, the game in
        # www/, so the app NW.js gets is the top folder.
        (self.game / "www" / "js").mkdir(parents=True)
        (self.game / "www" / "index.html").write_text("")
        (self.game / "package.json").write_text('{"name": "", "main": "www/index.html"}')
        # A commented-out assignment before the real one, and a "]" after it.
        header = ("// Generated by RPG Maker.\n// Do not edit this file directly.\n"
                  "// var $plugins = [];\nvar $plugins =\n")
        footer = "];\n// [end]\n"
        own = {"name": "Community_Basic", "status": True, "description": "[x] y", "parameters": {"a": "1"}}
        (self.game / "www" / "js" / "plugins.js").write_text(header + "[\n" + json.dumps(own) + "\n" + footer)
        nwjs = self.base / "nwjs"
        nwjs.mkdir()
        (nwjs / "nw").write_text("#!/bin/sh\n")
        (nwjs / "nw").chmod(0o755)
        self.env["NWJS_DIR"] = str(nwjs)
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for helper in ("sandbox-game-lib", "nwjs-save-slots.js", "nwjs-text-hook.js"):
            (helpers / helper).symlink_to(repo_path(helper))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\0" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        self.env["PATH"] = "/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        name = self.cli("--print-name", self.game).stdout.strip()

        def launch():
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = recorded.read_text().split("\0")[:-1]
            binds = {args[i + 2]: args[i + 1] for i, a in enumerate(args) if a == "--ro"}
            return args, binds

        def fix(args, binds):
            # As the command inside the sandbox runs it, with the bound files
            # in a folder of their own.
            source = self.base / "nwjs-plugins"
            shutil.rmtree(source, ignore_errors=True)
            source.mkdir()
            for target, file in binds.items():
                if target.startswith("/nwjs-plugins/"):
                    shutil.copy(file, source / target.rsplit("/", 1)[1])
            code, app = args[args.index("_") + 6], args[args.index("_") + 2]
            self.assertEqual(app, "/game")
            result = subprocess.run(["python3", "-I", "-c", code, str(self.game), str(source),
                                     "SandboxGameSaveSlots", "SandboxGameTextHook"],
                                    capture_output=True, text=True, check=True)
            self.assertNotIn("does not parse", result.stderr)
            text = (self.game / "www" / "js" / "plugins.js").read_text()
            self.assertTrue(text.startswith(header + "["), text)
            self.assertTrue(text.endswith(footer), text)
            return [p["name"] for p in json.loads(text[len(header):-len(footer)] + "]")]

        args, binds = launch()
        self.assertFalse([t for t in binds if t.startswith("/nwjs-plugins/")])
        self.assertEqual(fix(args, binds), ["Community_Basic"])
        (config / name).write_text("save_slots=1\ntext_hook=1\n")
        args, binds = launch()
        self.assertEqual(binds["/nwjs-plugins/SandboxGameSaveSlots.js"], str(helpers / "nwjs-save-slots.js"))
        self.assertEqual(binds["/nwjs-plugins/SandboxGameTextHook.js"], str(helpers / "nwjs-text-hook.js"))
        expected = ["Community_Basic", "SandboxGameSaveSlots", "SandboxGameTextHook"]
        self.assertEqual(fix(args, binds), expected)
        self.assertEqual(fix(args, binds), expected)            # not added twice
        plugins = self.game / "www" / "js" / "plugins"
        self.assertEqual((plugins / "SandboxGameSaveSlots.js").read_bytes(),
                         (repo_path("nwjs-save-slots.js")).read_bytes())
        # Turned off again: out of the list, and the copy is gone.
        (config / name).write_text("save_slots=0\ntext_hook=1\n")
        args, binds = launch()
        self.assertNotIn("/nwjs-plugins/SandboxGameSaveSlots.js", binds)
        self.assertEqual(fix(args, binds), ["Community_Basic", "SandboxGameTextHook"])
        self.assertFalse((plugins / "SandboxGameSaveSlots.js").exists())
        # A folder where a plugin went, a read-only temporary file and a link
        # where the new temporary file goes: the list is still put right, and
        # nothing is written through the link.
        (config / name).write_text("save_slots=0\ntext_hook=0\n")
        args, binds = launch()
        (plugins / "SandboxGameTextHook.js").unlink()
        (plugins / "SandboxGameTextHook.js").mkdir()
        listed = self.game / "www" / "js" / "plugins.js"
        (listed.parent / "plugins.js.tmp").write_text("")
        (listed.parent / "plugins.js.tmp").chmod(0o444)
        outside = self.base / "outside"
        outside.write_text("kept")
        (listed.parent / "plugins.js.sandbox-game.tmp").symlink_to(outside)
        self.assertEqual(fix(args, binds), ["Community_Basic"])
        self.assertEqual(outside.read_text(), "kept")
        # A list that does not parse is left as it is.
        shutil.copy(repo_path("nwjs-text-hook.js"), self.base / "nwjs-plugins" / "SandboxGameTextHook.js")
        (self.game / "www" / "js" / "plugins.js").write_text("var $plugins = eval(x);\n")
        code = args[args.index("_") + 6]
        result = subprocess.run(["python3", "-I", "-c", code, str(self.game), str(self.base / "nwjs-plugins"),
                                 "SandboxGameSaveSlots", "SandboxGameTextHook"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("does not parse", result.stderr)
        self.assertEqual((self.game / "www" / "js" / "plugins.js").read_text(), "var $plugins = eval(x);\n")

    def test_nwjs_plugins_work_on_mv_and_mz(self):
        # Against just enough of RPG Maker's classes to call them as it does.
        script = r"""
const vm = require("vm"), fs = require("fs");
const ESC = String.fromCharCode(27);
function game(mz, own = 20) {
    const copied = [], converted = [];
    let reads = 0;
    // MV's global save info: slot 1, and an autosave plugin's slot 999.
    const info = [null, {}];
    info[999] = {};
    const DataManager = {maxSavefiles() { return own; }};
    const StorageManager = {save() {}, remove(id) { delete info[id]; }};
    if (!mz) {
        DataManager.loadGlobalInfo = function () { reads++; return JSON.parse(JSON.stringify(info)); };
        DataManager.saveGlobalInfo = function () {};
        DataManager.isThisGameFile = function (id) { return !!this.loadGlobalInfo()[id]; };
    }
    function Window_Base() {}
    // As RPG Maker does: \V[n] filled in, every remaining backslash an escape.
    Window_Base.prototype.convertEscapeCharacters = function (text) {
        converted.push(text);
        return text.split("\\V[1]").join("42").split("\\").join(ESC);
    };
    function Window_Message() {}
    Window_Message.prototype = Object.create(Window_Base.prototype);
    Window_Message.prototype.startMessage = function () {
        this._textState = {index: 0, text: this.convertEscapeCharacters($gameMessage.allText())};
        this.started = true;
    };
    function Window_ChoiceList() {}
    Window_ChoiceList.prototype = Object.create(Window_Base.prototype);
    Window_ChoiceList.prototype.start = function () {};
    const $gameMessage = {text: "", list: [], speaker: "",
        allText() { return this.text; }, choices() { return this.list; },
        isChoice() { return this.list.length > 0; }, hasText() { return this.text !== ""; }};
    if (mz) $gameMessage.speakerName = function () { return this.speaker; };
    const context = vm.createContext({
        DataManager, StorageManager, Window_Message, Window_ChoiceList, $gameMessage, navigator: {},
        nw: {Clipboard: {get: () => ({set: (text) => copied.push(text)})}}});
    for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, "utf8"), context);
    return {DataManager, StorageManager, Window_Message, Window_ChoiceList, $gameMessage, copied,
            converted, reads: () => reads};
}
function check(ok, what) { if (!ok) throw new Error(what); }
// Not RPG Maker: nothing to change, and no error.
for (const file of process.argv.slice(1)) vm.runInContext(fs.readFileSync(file, "utf8"), vm.createContext({}));
for (const mz of [false, true]) {
    const g = game(mz);
    check(g.DataManager.maxSavefiles() === 500, "slots");
    // A game that has more keeps them.
    check(game(mz, 999).DataManager.maxSavefiles() === 999, "more slots of the game's own");
    if (!mz) {
        for (let i = 1; i <= 500; i++) g.DataManager.isThisGameFile(i);
        check(g.reads() === 1, "global info read " + g.reads() + " times");
        // An autosave past the last slot still loads.
        check(g.DataManager.isThisGameFile(999) === true, "the autosave slot");
        // What the game fills in is not kept unless saved.
        g.DataManager.loadGlobalInfo()[5] = {};
        check(g.DataManager.isThisGameFile(5) === false, "an unsaved change was kept");
        // A removed save is read anew.
        g.StorageManager.remove(1);
        check(g.DataManager.isThisGameFile(1) === false, "a removed save is still listed");
    }
    g.$gameMessage.speaker = "Ann";
    g.$gameMessage.text = "\\C[2]Gold: \\V[1]\\C[0]\\.\nTake it?";
    g.$gameMessage.list = ["\\I[5]Yes", "No"];
    const w = new g.Window_Message();
    w.startMessage();
    check(w.started, "the message did not start");
    const message = (mz ? "Ann\n" : "") + "Gold: 42\nTake it?\n\nYes\nNo";
    check(g.copied[0] === message, JSON.stringify(g.copied));
    // The message's text is converted once, by the game's own call.
    check(g.converted.filter((text) => text === g.$gameMessage.text).length === 1,
          JSON.stringify(g.converted));
    // Choices that went along with the message are not copied again.
    new g.Window_ChoiceList().start();
    g.$gameMessage.text = "";
    g.$gameMessage.list = ["Left", "Right"];
    new g.Window_ChoiceList().start();
    check(g.copied.length === 2 && g.copied[1] === "Left\nRight", JSON.stringify(g.copied));
    // Text in <> after a code with its [] is the message's, and a backslash
    // at a line's end or the message's leaves no escape behind.
    g.$gameMessage.speaker = "";
    g.$gameMessage.list = [];
    g.$gameMessage.text = "\\C[1]<System> Warning\\\nLine 2\\";
    new g.Window_Message().startMessage();
    check(g.copied[2] === "<System> Warning\nLine 2", JSON.stringify(g.copied));
}
console.log("plugins ok");
"""
        result = subprocess.run(["node", "-e", script, str(repo_path("nwjs-save-slots.js")),
                                 str(repo_path("nwjs-text-hook.js"))],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("plugins ok", result.stdout)

    def test_nwjs_version_choice_lists_and_binds_the_found_build(self):
        (self.game / "www").mkdir()
        (self.game / "www" / "index.html").write_text("")
        builds = self.home / ".local" / "share" / "nwjs"
        for version in ("0.40.0", "0.50.0"):
            build = builds / f"nwjs-v{version}-linux-x64"
            build.mkdir(parents=True)
            (build / "nw").write_text("#!/bin/sh\n")
            (build / "nw").chmod(0o755)
        self.env.pop("NWJS_DIR", None)
        self.assertEqual(self.cli("--list-nwjs").stdout.splitlines(), ["0.50.0", "0.40.0"])
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for helper in ("sandbox-game-lib", "nwjs-casefold.js"):
            (helpers / helper).symlink_to(repo_path(helper))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\0" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        name = self.cli("--print-name", self.game).stdout.strip()
        config = self.home / ".config" / "sandbox-game"
        (config / "games").mkdir(parents=True)
        (config / "games" / name).write_text("nwjs=0.40.0\n")
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        self.env["PATH"] = "/usr/bin:/bin"
        dialog = ROOT / "tests" / "dialog_recorder.py"
        self.env["SANDBOX_DIALOG"] = str(dialog)
        self.env["DIALOG_RECORD"] = str(self.base / "dialog.json")
        self.env["DIALOG_EXIT"] = "1"

        def launch():
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = recorded.read_text().split("\0")[:-1]
            mount = next(args[i:i + 3] for i, word in enumerate(args)
                         if word == "--ro" and args[i + 2] == "/nwjs")
            return Path(mount[1]), args

        build, args = launch()
        self.assertEqual(build.name, "nwjs-v0.40.0-linux-x64")
        self.assertIn("--nwjs-version=0.40.0", args)
        self.env["NWJS_DIR"] = str(builds / "nwjs-v0.50.0-linux-x64")
        build, args = launch()
        self.assertEqual(build.name, "nwjs-v0.50.0-linux-x64")
        self.assertNotIn("--nwjs-version=0.40.0", args)
        self.env.pop("NWJS_DIR")
        (config / "games" / name).write_text("nwjs=9.9.9\n")
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("9.9.9 not found", result.stderr)
        self.assertIn("0.50.0 0.40.0", result.stderr)

    def test_runtimes_are_not_taken_from_where_downloaded_games_go(self):
        # A game unpacked into ~/Games/mkxp-x, kawariki-x, godot-x or renpy-x
        # could look like a runtime and then run other games' sandboxes.
        games = self.home / "Games"
        (games / "mkxp-z").mkdir(parents=True)
        (games / "mkxp-z" / "mkxp-z").write_text("#!/bin/sh\n")
        (games / "mkxp-z" / "mkxp-z").chmod(0o755)
        (games / "kawariki" / "mkxp").mkdir(parents=True)
        (games / "kawariki" / "mkxp" / "preload.rb").write_text("")
        self.env.pop("MKXP_DIR", None)
        self.env.pop("KAWARIKI_DIR", None)
        result = self.cli("--headless", "--mkxp", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no mkxp-z runtime found", result.stderr)
        # The same folders where runtimes do belong are found.
        share = self.home / ".local" / "share"
        share.mkdir(parents=True, exist_ok=True)
        shutil.copytree(games / "mkxp-z", share / "mkxp-z")
        args = self.recorded_args("--mkxp")
        self.assertNotIn(str(games / "kawariki"), args)
        self.assertIn(["--ro-bind", str(share / "mkxp-z"), "/mkxp"],
                      [args[i:i + 3] for i in range(len(args))])
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2", folder=games / "godot-demo")
        result = self.cli("--headless", "--godot", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(str(games), result.stdout)
        self.renpy_windows_release()
        self.renpy_sdk(folder=games / "renpy-novel")
        env = {**self.env}
        result = subprocess.run(["bash", "-c", '. "$1"; renpy_sdks; godot_runtimes', "x",
                                 str(repo_path("sandbox-game-lib"))],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.stdout, "", result.stderr)

    def test_mkxp_kawariki_follows_the_preference_without_rewriting_the_config(self):
        mkxp = self.base / "mkxp-z"
        mkxp.mkdir()
        (mkxp / "mkxp-z").write_text("#!/bin/sh\nexit 0\n")
        (mkxp / "mkxp-z").chmod(0o755)
        (mkxp / "mkxp.json").write_text('{"fontSub": ["Arial>Liberation Sans"]}\n')
        kawariki = self.home / ".local" / "share" / "kawariki"
        (kawariki / "mkxp").mkdir(parents=True)
        (kawariki / "mkxp" / "preload.rb").write_text("# preload\n")
        self.env.pop("KAWARIKI_DIR", None)
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        capture.mkdir(parents=True)
        baseline = ('{\n'
                    '  // keep this comment\n'
                    '  "preloadScript": [\n'
                    '    "/mkxp/scripts/preload/win32_wrap.rb",\n'
                    '  ],\n'
                    '  "fontSub": ["Arial>Liberation Sans"],\n'
                    '}\n')
        (capture / "mkxp.json").write_text(baseline)
        args = self.recorded_args("--mkxp=" + str(mkxp))
        self.assertIn(["--ro-bind", str(kawariki), "/kawariki"],
                      [args[i:i + 3] for i in range(len(args))])
        added = (capture / "mkxp.json").read_text()
        self.assertIn('"/kawariki/mkxp/preload.rb"', added)
        # Last, after win32_wrap, which it replaces for games that use Win32API.
        self.assertLess(added.index("win32_wrap.rb"), added.index("/kawariki/mkxp/preload.rb"))
        self.assertIn("keep this comment", added)
        self.assertIn('"fontSub": ["Arial>Liberation Sans"]', added)
        # Turning it off removes only the entry, leaving the original bytes.
        config = self.home / ".config" / "sandbox-game"
        (config / "games").mkdir(parents=True, exist_ok=True)
        (config / "games" / name).write_text("kawariki=0\n")
        args = self.recorded_args("--mkxp=" + str(mkxp))
        self.assertNotIn(["--ro-bind", str(kawariki), "/kawariki"],
                         [args[i:i + 3] for i in range(len(args))])
        self.assertEqual((capture / "mkxp.json").read_text(), baseline)
        # Installed or not, kawariki=0 leaves the launch alone.
        (config / "games" / name).unlink()
        shutil.rmtree(kawariki)
        (capture / "mkxp.json").write_text(baseline)
        args = self.recorded_args("--mkxp=" + str(mkxp))
        self.assertNotIn("/kawariki", args)
        self.assertNotIn("/kawariki/mkxp/preload.rb", (capture / "mkxp.json").read_text())

    def test_mkxp_without_a_preload_script_warns_and_is_left_alone(self):
        mkxp = self.base / "mkxp-z"
        mkxp.mkdir()
        (mkxp / "mkxp-z").write_text("#!/bin/sh\nexit 0\n")
        (mkxp / "mkxp-z").chmod(0o755)
        kawariki = self.home / ".local" / "share" / "kawariki"
        (kawariki / "mkxp").mkdir(parents=True)
        (kawariki / "mkxp" / "preload.rb").write_text("# preload\n")
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        capture.mkdir(parents=True)
        original = '{"gameFolder": "/game"}\n'
        (capture / "mkxp.json").write_text(original)
        self.recorded_args("--mkxp=" + str(mkxp))
        result = self.cli("--headless", "--mkxp=" + str(mkxp), self.game, "/bin/true")
        self.assertIn("no preloadScript array", result.stderr)
        self.assertEqual((capture / "mkxp.json").read_text(), original)

    def test_nwjs_casefold_covers_node_fs_reads_and_writes(self):
        runtime = self.base / "node-runtime"
        app = runtime / "app"
        (app / "Img" / "Pictures").mkdir(parents=True)
        (app / "Img" / "Pictures" / "b.png").write_text("image")
        (app / "Save").mkdir()
        (app / "Save" / "old.sav").write_text("old")
        outside = runtime / "Outside"
        outside.mkdir()
        (outside / "File.txt").write_text("outside")
        script = r'''
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const root = process.argv[2];
const casefold = process.argv[3];
process.chdir(root);
class Media {
    get src() { return this._src; }
    set src(value) { this._src = value; }
}
global.FontFace = class { constructor() {} };
global.window = { fetch: async () => {}, FontFace: global.FontFace };
global.document = { baseURI: "chrome-extension://test/" };
global.location = { protocol: "chrome-extension:", host: "test" };
global.nw = { __dirname: root };
// The first load wraps fs only: a page's element classes are not there yet.
require(casefold);
global.HTMLImageElement = Media;
global.HTMLMediaElement = Media;
global.HTMLSourceElement = Media;
global.XMLHttpRequest = class { open() {} };
// A reload runs the script again on the same fs module. Its URL correction
// must still see the real file system, not the wrappers the first run left.
delete require.cache[require.resolve(casefold)];
require(casefold);
const image = new Media();
image.src = "chrome-extension://test/img/pictures/B.PNG";
assert(image.src.endsWith("/Img/Pictures/b.png"), image.src);

assert.strictEqual(fs.readFileSync(path.join(root, "img/pictures/B.PNG"), "utf8"), "image");
assert.strictEqual(fs.readFileSync(path.join(root, "img/pictures/b.png"), "utf8"), "image");
assert(fs.existsSync(path.join(root, "IMG/PICTURES/B.PNG")));
assert(fs.statSync(path.join(root, "img/Pictures/b.png")).isFile());
assert(fs.lstatSync(path.join(root, "Img/pictures/b.png")).isFile());
fs.accessSync(path.join(root, "img/pictures/b.png"));
assert(fs.readdirSync(path.join(root, "IMG")).includes("Pictures"));
const fd = fs.openSync(path.join(root, "img/PICTURES/B.PNG"), "r");
fs.closeSync(fd);
fs.closeSync(fs.openSync(path.join(root, "img/PICTURES/B.PNG")));
assert.strictEqual(fs.readFileSync(path.join(root, "..", "Outside", "File.txt"), "utf8"), "outside");
assert.throws(() => fs.readFileSync(path.join(root, "img/pictures/Missing.png")), /ENOENT/);

// open() folds by its flags: read-only reads, creating and writing write.
const readFd = fs.openSync(path.join(root, "SAVE", "OLD.SAV"), "r");
fs.closeSync(readFd);
const writeFd = fs.openSync(path.join(root, "SAVE", "created.sav"), "w");
fs.writeSync(writeFd, "created");
fs.closeSync(writeFd);
assert.strictEqual(fs.readFileSync(path.join(root, "save/created.sav"), "utf8"), "created");
const numericFd = fs.openSync(path.join(root, "SAVE", "numeric.sav"),
                              fs.constants.O_CREAT | fs.constants.O_WRONLY);
fs.writeSync(numericFd, "numeric");
fs.closeSync(numericFd);
assert.strictEqual(fs.readFileSync(path.join(root, "save/numeric.sav"), "utf8"), "numeric");

// open() without a creating flag changes the file that exists under another
// case, and creates nothing new.
const rwFd = fs.openSync(path.join(root, "SAVE", "OLD.SAV"), "r+");
fs.writeSync(rwFd, "OLD", 0);
fs.closeSync(rwFd);
assert.strictEqual(fs.readFileSync(path.join(root, "Save/old.sav"), "utf8"), "OLD");
const rwNumeric = fs.openSync(path.join(root, "SAVE", "OLD.SAV"), fs.constants.O_RDWR);
fs.writeSync(rwNumeric, "old", 0);
fs.closeSync(rwNumeric);
assert.strictEqual(fs.readFileSync(path.join(root, "Save/old.sav"), "utf8"), "old");
assert(!fs.readdirSync(path.join(root, "Save")).includes("OLD.SAV"));
// A creating open still writes the exact name under a folded folder.
const newFd = fs.openSync(path.join(root, "SAVE", "Wrote.SAV"), "w");
fs.writeSync(newFd, "wrote");
fs.closeSync(newFd);
assert.strictEqual(fs.readFileSync(path.join(root, "Save/Wrote.SAV"), "utf8"), "wrote");
assert(fs.readdirSync(path.join(root, "Save")).includes("Wrote.SAV"));
assert(!fs.readdirSync(path.join(root, "Save")).includes("wrote.sav"));

// Calls on a file that already exists find it under another case.
fs.writeFileSync(path.join(root, "Save", "unlink.sav"), "unlink");
fs.unlinkSync(path.join(root, "SAVE", "UNLINK.SAV"));
assert(!fs.readdirSync(path.join(root, "Save")).includes("unlink.sav"));
fs.writeFileSync(path.join(root, "Save", "rm.sav"), "rm");
fs.rmSync(path.join(root, "SAVE", "RM.SAV"));
assert(!fs.readdirSync(path.join(root, "Save")).includes("rm.sav"));
fs.writeFileSync(path.join(root, "Save", "chmod.sav"), "chmod");
fs.chmodSync(path.join(root, "SAVE", "CHMOD.SAV"), 0o600);
assert.strictEqual(fs.statSync(path.join(root, "Save/chmod.sav")).mode & 0o777, 0o600);
const when = new Date(1000000000000);
fs.writeFileSync(path.join(root, "Save", "utimes.sav"), "utimes");
fs.utimesSync(path.join(root, "SAVE", "UTIMES.SAV"), when, when);
assert.strictEqual(fs.statSync(path.join(root, "Save/utimes.sav")).mtime.getTime(),
                   when.getTime());
fs.writeFileSync(path.join(root, "Save", "truncate.sav"), "truncate");
fs.truncateSync(path.join(root, "SAVE", "TRUNCATE.SAV"), 2);
assert.strictEqual(fs.readFileSync(path.join(root, "Save/truncate.sav"), "utf8"), "tr");

// More write, two-path and read calls, all against the same folded names.
fs.appendFileSync(path.join(root, "SAVE", "created.sav"), "+more");
assert.strictEqual(fs.readFileSync(path.join(root, "save/created.sav"), "utf8"), "created+more");
fs.copyFileSync(path.join(root, "IMG/PICTURES/B.PNG"), path.join(root, "SAVE", "copy.png"));
assert.strictEqual(fs.readFileSync(path.join(root, "save/copy.png"), "utf8"), "image");
fs.linkSync(path.join(root, "SAVE", "created.sav"), path.join(root, "SAVE", "hard.sav"));
assert.strictEqual(fs.readFileSync(path.join(root, "save/hard.sav"), "utf8"), "created+more");
fs.symlinkSync("created.sav", path.join(root, "SAVE", "link.sav"));
assert.strictEqual(fs.readlinkSync(path.join(root, "SAVE", "LINK.SAV")), "created.sav");
assert.strictEqual(fs.realpathSync(path.join(root, "IMG/PICTURES/B.PNG")),
                   path.join(root, "Img/Pictures/b.png"));
assert.strictEqual(typeof fs.realpathSync.native, "function");
assert.strictEqual(fs.realpathSync.native(path.join(root, "IMG/PICTURES/B.PNG")),
                   path.join(root, "Img/Pictures/b.png"));
assert.strictEqual(typeof fs.realpath.native, "function");
const opened = fs.opendirSync(path.join(root, "IMG"));
assert(opened.readSync().name);
opened.closeSync();

async function main() {
    assert.strictEqual(await new Promise((resolve, reject) =>
        fs.readFile(path.join(root, "img/PICTURES/B.PNG"), "utf8",
                    (error, data) => error ? reject(error) : resolve(data))), "image");
    await new Promise((resolve, reject) =>
        fs.stat(path.join(root, "img/pictures/b.png"),
                (error) => error ? reject(error) : resolve()));
    await new Promise((resolve, reject) =>
        fs.access(path.join(root, "img/pictures/b.png"),
                  (error) => error ? reject(error) : resolve()));
    await new Promise((resolve, reject) =>
        fs.open(path.join(root, "img/PICTURES/B.PNG"), "r",
                (error, fd) => error ? reject(error) : (fs.closeSync(fd), resolve())));
    await new Promise((resolve, reject) =>
        fs.readdir(path.join(root, "IMG"),
                   (error, names) => error ? reject(error) : resolve(assert(names.includes("Pictures")))));
    assert(await new Promise((resolve) => fs.exists(path.join(root, "IMG"), resolve)));
    assert.strictEqual(await fs.promises.readFile(path.join(root, "img/PICTURES/B.PNG"), "utf8"), "image");
    assert((await fs.promises.stat(path.join(root, "img/pictures/b.png"))).isFile());
    await fs.promises.access(path.join(root, "img/pictures/b.png"));
    const handle = await fs.promises.open(path.join(root, "img/PICTURES/B.PNG"), "r");
    await handle.close();
    assert((await fs.promises.readdir(path.join(root, "IMG"))).includes("Pictures"));
    const writer = await fs.promises.open(path.join(root, "SAVE", "promise.sav"), "w");
    await writer.writeFile("promise");
    await writer.close();
    assert.strictEqual(fs.readFileSync(path.join(root, "save/promise.sav"), "utf8"), "promise");
    await new Promise((resolve, reject) => {
        const stream = fs.createWriteStream(path.join(root, "SAVE", "stream.sav"));
        stream.on("error", reject);
        stream.end("stream", resolve);
    });
    assert.strictEqual(fs.readFileSync(path.join(root, "save/stream.sav"), "utf8"), "stream");
    // The stream opens asynchronously: a miss in its folder between the call
    // and the open must not hide the file it then creates.
    const streamed = fs.createWriteStream(path.join(root, "SAVE", "streamed.sav"));
    assert(!fs.existsSync(path.join(root, "SAVE", "absent.sav")));
    await new Promise((resolve, reject) => {
        streamed.on("error", reject);
        streamed.on("close", resolve);
        streamed.end("streamed");
    });
    assert(fs.existsSync(path.join(root, "SAVE", "STREAMED.SAV")));

    // Creating writes resolve the folder, never the final name.
    fs.writeFileSync(path.join(root, "SAVE", "slot1.sav"), "one");
    assert.strictEqual(fs.readFileSync(path.join(root, "save/slot1.sav"), "utf8"), "one");
    await new Promise((resolve, reject) =>
        fs.writeFile(path.join(root, "SAVE", "slot2.sav"), "two",
                     (error) => error ? reject(error) : resolve()));
    await fs.promises.writeFile(path.join(root, "SAVE", "slot3.sav"), "three");
    fs.mkdirSync(path.join(root, "SAVE", "NewFolder"));
    assert(fs.statSync(path.join(root, "save/NewFolder")).isDirectory());
    fs.renameSync(path.join(root, "SAVE", "slot1.sav"), path.join(root, "SAVE", "renamed.sav"));
    assert.strictEqual(fs.readFileSync(path.join(root, "save/renamed.sav"), "utf8"), "one");
    await new Promise((resolve, reject) =>
        fs.unlink(path.join(root, "SAVE", "slot2.sav"),
                  (error) => error ? reject(error) : resolve()));
    await fs.promises.unlink(path.join(root, "SAVE", "slot3.sav"));
    fs.rmSync(path.join(root, "SAVE", "copy.png"));
    assert(!fs.existsSync(path.join(root, "save/copy.png")));
    fs.mkdirSync(path.join(root, "SAVE", "TempDir"));
    fs.rmdirSync(path.join(root, "SAVE", "TempDir"));
    assert(!fs.existsSync(path.join(root, "save/TempDir")));

    // The promise forms fold the name of an existing file too.
    const later = new Date(1100000000000);
    fs.writeFileSync(path.join(root, "Save", "promise-existing.sav"), "promise");
    await fs.promises.chmod(path.join(root, "SAVE", "PROMISE-EXISTING.SAV"), 0o640);
    assert.strictEqual((await fs.promises.stat(path.join(root, "Save/promise-existing.sav"))).mode
                       & 0o777, 0o640);
    await fs.promises.utimes(path.join(root, "SAVE", "PROMISE-EXISTING.SAV"), later, later);
    assert.strictEqual((await fs.promises.stat(path.join(root, "Save/promise-existing.sav")))
                       .mtime.getTime(), later.getTime());
    await fs.promises.truncate(path.join(root, "SAVE", "PROMISE-EXISTING.SAV"), 2);
    assert.strictEqual(await fs.promises.readFile(path.join(root, "Save/promise-existing.sav"),
                                                  "utf8"), "pr");
    await fs.promises.rm(path.join(root, "SAVE", "PROMISE-EXISTING.SAV"));
    assert(!fs.readdirSync(path.join(root, "Save")).includes("promise-existing.sav"));
    fs.writeFileSync(path.join(root, "Save", "promise-unlink.sav"), "unlink");
    await fs.promises.unlink(path.join(root, "SAVE", "PROMISE-UNLINK.SAV"));
    assert(!fs.readdirSync(path.join(root, "Save")).includes("promise-unlink.sav"));

    // A file added after the folder was read is found by a case-blind miss.
    fs.readdirSync(root);
    fs.writeFileSync(path.join(root, "New.dat"), "new");
    assert(fs.existsSync(path.join(root, "NEW.DAT")));
    console.log("fs wrappers ok");
}
main().catch((error) => { console.error(error); process.exit(1); });
'''
        result = subprocess.run(["node", "-e", script, "casefold", str(app),
                                 str(repo_path("nwjs-casefold.js"))],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("fs wrappers ok", result.stdout)
        # The last write landed in the existing Save folder, not a new SAVE.
        self.assertFalse((app / "SAVE").exists())
        self.assertTrue((app / "Save" / "NewFolder").is_dir())

    def test_a_game_can_turn_off_the_defaults_gamescope_options(self):
        # The defaults say fullscreen at 1920x1080. A game's own "no override,
        # not fullscreen" has to be written, as an empty value, or the
        # defaults' options come back at launch; while an unchanged answer
        # keeps the game following the defaults.
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        for script in ("sandbox-game", "sandbox-game-lib"):
            (bindir / script).symlink_to(repo_path(script))
        config = self.home / ".config" / "sandbox-game"
        config.mkdir(parents=True)
        (config / "defaults").write_text("gamescope_args=-f -W 1920 -H 1080\n")
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        self.prepare_dialog(["X11, in gamescope (private Xwayland)", "", "", "",
                             "", "This game only"])
        name = self.cli("--print-name", self.game).stdout.strip()
        own = config / "games" / name

        def save(gs_form):
            self.env["TEST_GS_FORM"] = gs_form
            result = subprocess.run([str(repo_path("Sandbox game preferences"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return [l for l in own.read_text().splitlines() if l.startswith("gamescope_args")]

        def effective():
            return subprocess.run(["bash", "-c", f'. "{repo_path("sandbox-game-lib")}"; '
                                   f'NAME={name}; cfg_get gamescope_args unset'],
                                  env=self.env, capture_output=True, text=True).stdout.strip()

        self.assertEqual(save("1920x1080\tYes"), [])            # as inherited: no line
        self.assertEqual(effective(), "-f -W 1920 -H 1080")
        self.assertEqual(save("No override (the game's own size)\tNo"), ["gamescope_args="])
        self.assertEqual(effective(), "")

    def test_saving_defaults_keeps_their_hidden_gamescope_arguments(self):
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        config = self.home / ".config" / "sandbox-game"
        (config / "games").mkdir(parents=True)
        defaults = config / "defaults"
        own = config / "games" / "game"
        own.write_text("gamescope_args=-r 30\n")
        form = ["X11, in gamescope (private Xwayland)", "Off", "Off", "All games (defaults)"]
        for initial in ("--adaptive-sync -r 60", ""):
            for resolution, fullscreen in (("No override (the game's own size)", "No"), ("1280x720", "Yes")):
                with self.subTest(initial=initial, resolution=resolution, fullscreen=fullscreen):
                    defaults.write_text("gamescope_args=" + initial + "\n")
                    self.env["TEST_GS_FORM"] = resolution + "\t" + fullscreen
                    self.preferences(form)
                    settings = dict(line.split("=", 1) for line in defaults.read_text().splitlines()
                                    if "=" in line)
                    visible = "-W 1280 -H 720 -f" if fullscreen == "Yes" else ""
                    expected = " ".join(part for part in (visible, initial) if part)
                    self.assertEqual(settings.get("gamescope_args", ""), expected)
                    self.assertEqual(own.read_text(), "gamescope_args=-r 30\n")

    def test_saving_game_keeps_inherited_hidden_gamescope_arguments(self):
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        config = self.home / ".config" / "sandbox-game"
        config.mkdir(parents=True)
        defaults = config / "defaults"
        defaults.write_text("gamescope_args=--adaptive-sync -r 60\n")
        self.env["TEST_GS_FORM"] = "1280x720\tYes"
        _, saved = self.preferences(["X11, in gamescope (private Xwayland)", "Off", "Off", "This game only"])
        self.assertEqual(saved["gamescope_args"], "-W 1280 -H 720 -f --adaptive-sync -r 60")
        self.assertEqual(defaults.read_text(), "gamescope_args=--adaptive-sync -r 60\n")

    def test_pgmmv_launcher_and_preferences_agree(self):
        # Encrypted project data is recognised without parsing it. Selecting
        # the Windows player or the project must keep the same sandbox key.
        project = self.game / "Resources" / "Data" / "Project.json"
        project.parent.mkdir(parents=True)
        project.write_bytes(b"enc\0not-json")
        exe = self.game / "player.exe"
        exe.touch()
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        self.env["PATH"] = "/usr/bin:/bin"
        self.env["PGMMV_DIR"] = str(self.base / "player bundle")
        for selection in (self.game, exe, project, project.parent, project.parent.parent):
            with self.subTest(selection=selection):
                self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(selection)
                result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                args = recorded.read_text().splitlines()
                self.assertEqual(args[-1], str(self.game))
                self.assertIn("--pgmmv=" + self.env["PGMMV_DIR"], args)
                self.assertNotIn("--proton", args)
                combos, _ = self.preferences([], selection, gamedir=self.game)
                self.assertNotIn("Proton version", combos)
                self.assertNotIn("Mod loaders", combos)
        # A shipped Linux launcher remains the first choice for the folder.
        (self.game / "native.sh").write_text("#!/bin/sh\n")
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(recorded.read_text().splitlines()[-1], "/game/native.sh")

    def test_pgmmv_bundle_and_display(self):
        bundle = self.home / ".local" / "opt" / "pgmmv-player-decrypt-1"
        (bundle / "bin").mkdir(parents=True)
        player = bundle / "bin" / "pgmmv-player"
        player.write_text("#!/bin/sh\n")
        player.chmod(0o755)
        for display, session in (([], "x11"), (["--wayland"], "wayland"),
                                 (["--headless"], "x11")):
            with self.subTest(display=display):
                args = self.recorded_args("--pgmmv", *display)
                self.assertIn(["--ro-bind", str(bundle), "/pgmmv"],
                              [args[i:i + 3] for i in range(len(args))])
                self.assertIn(["--setenv", "XDG_SESSION_TYPE", session],
                              [args[i:i + 3] for i in range(len(args))])
                self.assertIn(["--ro", "/pgmmv"],
                              [args[i:i + 2] for i in range(len(args))])
                self.assertEqual(args[-3:], ["/pgmmv/bin/pgmmv-player",
                                             "--game-dir=/game", "/bin/true"])
        # The command is optional, and an explicit environment path wins.
        self.env["PGMMV_DIR"] = str(bundle)
        result = self.cli("--headless", "--pgmmv=/missing", self.game)
        self.assertEqual(json.loads(result.stdout)[-2:],
                         ["/pgmmv/bin/pgmmv-player", "--game-dir=/game"])
        self.env.pop("PGMMV_DIR")
        result = self.cli("--headless", "--pgmmv=/missing", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PGMMV_DIR", result.stderr)
        for other in ("--proton", "--mkxp"):
            result = self.cli("--pgmmv", other, self.game, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mutually exclusive", result.stderr)

    def renpy_windows_release(self, version="8.3.7.24061811", name="Game"):
        """A Ren'Py game as its Windows package has it: no Linux runtime, no .sh."""
        (self.game / "renpy").mkdir(exist_ok=True)
        (self.game / "renpy" / "vc_version.py").write_text(
            f"branch = 'fix'\nofficial = True\nversion = '{version}'\n")
        (self.game / "game").mkdir(exist_ok=True)
        (self.game / "lib" / "python3.9").mkdir(parents=True, exist_ok=True)
        (self.game / "lib" / "py3-windows-x86_64").mkdir(exist_ok=True)
        (self.game / f"{name}.py").write_text("# start script\n")
        (self.game / f"{name}.exe").write_bytes(b"MZ")
        (self.game / f"{name}-32.exe").write_bytes(b"MZ")

    def renpy_sdk(self, version="8.3.7.24061811", folder=None, wayland=True,
                  stub="#!/bin/sh\n"):
        sdk = folder or self.home / ".local" / "share" / f"renpy-{version.rsplit('.', 1)[0]}-sdk"
        lib = sdk / "lib" / f"py3-linux-{os.uname().machine}"
        lib.mkdir(parents=True)
        (sdk / "renpy").mkdir()
        (sdk / "renpy" / "vc_version.py").write_text(f"version = u'{version}'\n")
        # Ren'Py's own renpy.sh, cut down: the starter named after the script.
        (sdk / "renpy.sh").write_text(
            '#!/bin/sh\nROOT=$(dirname "$0")\nBASEFILE=$(basename "$0" .sh)\n'
            f'exec "$ROOT/lib/py3-linux-{os.uname().machine}/$BASEFILE" "$@"\n')
        for entry in ("renpy", "python"):
            (lib / entry).write_text(stub)
            (lib / entry).chmod(0o755)
        drivers = b"\0SDL X11 video driver\0" + (b"SDL Wayland video driver\0" if wayland else b"")
        (lib / "librenpython.so").write_bytes(drivers)
        return sdk

    def test_renpy_windows_release_launches_natively_once_its_sdk_is_there(self):
        self.renpy_windows_release()
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        recorded = self.base / "launched"
        notes = self.base / "notes"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        notify = bindir / "notify-send"
        notify.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{notes}"\n')
        notify.chmod(0o755)
        self.env["PATH"] = f"{bindir}:/usr/bin:/bin"
        def launch(selection):
            notes.unlink(missing_ok=True)
            self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(selection)
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return recorded.read_text().splitlines(), notes.read_text()
        # Without the SDK: Proton, as before, and a note on how to do better.
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, sdk=False):
                args, note = launch(selection)
                self.assertIn("--proton", args)
                self.assertNotIn("--renpy", args)
                # Its own starter, not a choice with Game-32.exe.
                self.assertEqual(args[-1], "/game/Game.exe")
                self.assertIn("Ren'Py 8.3.7 SDK", note)
        # With it: natively, the runtime being the program.
        self.renpy_sdk()
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, sdk=True):
                args, note = launch(selection)
                self.assertIn("--renpy", args)
                self.assertNotIn("--proton", args)
                self.assertEqual(args[-1], str(self.game))
                self.assertNotIn("SDK", note)
                combos, _ = self.preferences([], selection, gamedir=self.game)
                self.assertNotIn("Proton version", combos)
        # Launch with Proton still has the last word.
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        (config / "game").write_text("launch_with=proton\n")
        args, note = launch(self.game)
        self.assertIn("--proton", args)
        self.assertEqual(args[-1], "/game/Game.exe")
        self.assertNotIn("SDK", note)

    def test_godot_windows_export_launches_natively_once_its_runtime_is_there(self):
        self.godot_windows_release("4.2.2")
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for name in ("sandbox-game-lib", "sandbox-godot-pack"):
            (helpers / name).symlink_to(repo_path(name))
        recorded = self.base / "launched"
        notes = self.base / "notes"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        notify = bindir / "notify-send"
        notify.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{notes}"\n')
        notify.chmod(0o755)
        self.env["PATH"] = f"{bindir}:/usr/bin:/bin"
        def launch(selection):
            notes.unlink(missing_ok=True)
            self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(selection)
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return recorded.read_text().splitlines(), notes.read_text()
        # Without the runtime: Proton, as before, and a note on how to do better.
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, runtime=False):
                args, note = launch(selection)
                self.assertIn("--proton", args)
                self.assertNotIn("--godot", args)
                self.assertEqual(args[-1], "/game/Game.exe")
                self.assertIn("Godot 4.2.2 runtime", note)
        # With it: natively, the runtime being the program.
        self.godot_runtime("4.2.2")
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, runtime=True):
                args, note = launch(selection)
                self.assertIn("--godot", args)
                self.assertNotIn("--proton", args)
                self.assertEqual(args[-1], str(self.game))
                self.assertNotIn("runtime", note)
                combos, _ = self.preferences([], selection, gamedir=self.game)
                self.assertNotIn("Proton version", combos)

    def test_renpy_windows_release_runs_on_its_sdks_runtime(self):
        self.renpy_windows_release()
        sdk = self.renpy_sdk()
        lib = sdk / "lib" / f"py3-linux-{os.uname().machine}"
        inside = f"/game/lib/py3-linux-{os.uname().machine}"
        args = self.recorded_args("--renpy", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        # Each runtime entry where a Linux release has it, the starter once
        # more under the game's name, renpy.sh as Game.sh -- all over the
        # overlay, so bound after it.
        binds = [["--ro-bind", str(lib / "renpy"), f"{inside}/renpy"],
                 ["--ro-bind", str(lib / "python"), f"{inside}/python"],
                 ["--ro-bind", str(lib / "librenpython.so"), f"{inside}/librenpython.so"],
                 ["--ro-bind", str(lib / "renpy"), f"{inside}/Game"],
                 ["--ro-bind", str(sdk / "renpy.sh"), "/game/Game.sh"]]
        overlay = args.index("--overlay")
        for bind in binds:
            self.assertIn(bind, triples)
            self.assertGreater(triples.index(bind), overlay)
        self.assertIn(["--ro", "/game/Game.sh"], [args[i:i + 2] for i in range(len(args))])
        self.assertEqual(args[-3:], ["/bin/sh", "/game/Game.sh", "/bin/true"])
        # Nothing of the SDK lands in the game's folder.
        self.assertFalse((self.game / "Game.sh").exists())
        # The SDK named outright, or by $RENPY_SDK_DIR, which wins.
        other = self.renpy_sdk(folder=self.base / "elsewhere sdk")
        args = self.recorded_args("--renpy=" + str(other), "--headless")
        self.assertIn(["--ro-bind", str(other / "renpy.sh"), "/game/Game.sh"],
                      [args[i:i + 3] for i in range(len(args))])
        self.env["RENPY_SDK_DIR"] = str(sdk)
        args = self.recorded_args("--renpy=" + str(other), "--headless")
        self.assertIn(["--ro-bind", str(sdk / "renpy.sh"), "/game/Game.sh"],
                      [args[i:i + 3] for i in range(len(args))])
        self.env.pop("RENPY_SDK_DIR")
        for exclusive in ("--proton", "--mkxp", "--pgmmv"):
            result = self.cli("--renpy", exclusive, self.game, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mutually exclusive", result.stderr)

    def test_renpy_needs_the_sdk_of_the_games_version(self):
        self.renpy_windows_release()
        self.recorded_args("--headless")             # makes the recorder
        result = self.cli("--headless", "--renpy", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sandbox-get-runtime renpy 8.3.7", result.stderr)
        self.assertIn("https://www.renpy.org/dl/8.3.7/", result.stderr)
        self.assertIn("renpy-8.3.7-sdk.tar.bz2", result.stderr)
        # Another release will not do, named or found.
        older = self.renpy_sdk("8.3.6.24060707")
        result = self.cli("--headless", "--renpy", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no Ren'Py 8.3.7 SDK", result.stderr)
        result = self.cli("--headless", "--renpy=" + str(older), self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must match", result.stderr)
        # Another build of the same release does, with a note.
        self.renpy_sdk("8.3.7.24070101")
        result = self.cli("--headless", "--renpy", self.game, "/bin/true")
        self.assertIn("note: Ren'Py 8.3.7.24061811 on the runtime of SDK 8.3.7.24070101", result.stderr)
        # A game with a Linux runtime or launcher of its own runs that instead.
        (self.game / "Game.sh").write_text("#!/bin/sh\n")
        result = self.cli("--headless", "--renpy", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("released for Windows only", result.stderr)

    def test_renpy_sdk_without_wayland_driver_gets_xwayland(self):
        self.renpy_windows_release("7.3.5")
        (self.game / "renpy" / "vc_version.py").write_text("vc_version = 6064\n")
        (self.game / "renpy" / "__init__.py").write_text("version_tuple = (7, 3, 5, vc_version)\n")
        sdk = self.renpy_sdk("7.3.5", wayland=False)
        (sdk / "renpy" / "vc_version.py").write_text("vc_version = 6064\n")
        (sdk / "renpy" / "__init__.py").write_text("version_tuple = (7, 3, 5, vc_version)\n")
        args = self.recorded_args("--renpy", "--wayland")
        self.assertIn("gamescope", args)
        self.assertNotIn("SDL_VIDEODRIVER", args)

    def test_renpy_windows_release_writes_stay_in_the_sandbox(self):
        self.renpy_windows_release()
        machine = os.uname().machine
        self.renpy_sdk(stub='#!/bin/sh -e\n'
                            f'test "$0" = /game/lib/py3-linux-{machine}/Game\n'
                            'test -f /game/Game.py\n'
                            'test ! -w "$0"\n'
                            'test ! -w /game/Game.sh\n'
                            'printf "%s" "$*" > /game/started.txt\n')
        self.cli("--headless", "--renpy", self.game, "--arg")
        capture = self.home / "game-sandboxes" / "game"
        self.assertEqual((capture / "overlay/rw" / "started.txt").read_text(), "--arg")
        self.assertFalse((self.game / "started.txt").exists())
        self.assertFalse((self.game / "Game.sh").exists())
        self.assertFalse((self.game / "lib" / f"py3-linux-{machine}").exists())

    def test_renpy_reads_and_writes_the_proton_runs_saves(self, close=None):
        # A real launch: what the Proton run saved is there at ~/.renpy, and
        # what the native run saves goes back to the prefix, where
        # --remove-prefix will find it. CLOSE(roaming), when given, makes the
        # prefix's folders the sandbox's own first.
        self.renpy_windows_release()
        self.renpy_sdk(stub='#!/bin/sh -e\n'
                            'cat "$HOME/.renpy/Game-1/persistent" > /game/seen.txt\n'
                            'printf new > "$HOME/.renpy/Game-1/save-1"\n')
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "RenPy" / "Game-1").mkdir(parents=True)
        (roaming / "RenPy" / "Game-1" / "persistent").write_text("from proton")
        if close:
            close(roaming)
        self.cli("--headless", "--renpy", self.game)
        self.reclaim()
        self.assertEqual((capture / "overlay/rw/seen.txt").read_text(), "from proton")
        self.assertEqual((roaming / "RenPy/Game-1/save-1").read_text(), "new")
        self.assertFalse((capture / "home/.renpy/Game-1").exists())

    def godot_windows_release(self, version="4.2.2", name="Game", pack="same", settings=None,
                              folder=None):
        """A Godot Windows export: NAME.exe and its pack, or an embedded one,
        with these project SETTINGS, in FOLDER (the game folder)."""
        folder = folder or self.game
        files = [] if settings is None else [("project.binary", 0, project_binary(settings))]
        data = godot_pack(version, files)
        exe = folder / f"{name}.exe"
        if pack == "embedded":
            exe.write_bytes(b"MZ" + data + struct.pack("<Q", len(data)) + b"GDPC")
        else:
            exe.write_bytes(b"MZ")
        if pack == "same":
            (folder / f"{name}.pck").write_bytes(data)
        elif pack == "upper":
            (folder / f"{name.upper()}.PCK").write_bytes(data)
        return data

    def godot_runtime(self, version="4.2.2", folder=None):
        """The official Linux runtime of VERSION, as an installed template."""
        parts = version.split(".")
        release = ".".join(parts[:2] + ([parts[2]] if parts[2] != "0" else []))
        tree = "templates" if parts[0] == "3" else "export_templates"
        folder = folder or self.home / ".local" / "share" / "godot" / tree / f"{release}.stable"
        folder.mkdir(parents=True)
        (folder / "version.txt").write_text(release + ".stable\n")
        arch = os.uname().machine
        if parts[0] == "3":
            name = "linux_x11_arm64_release" if arch in ("aarch64", "arm64") \
                else "linux_x11_64_release"
        else:
            name = "linux_release.arm64" if arch in ("aarch64", "arm64") \
                else "linux_release.x86_64"
        runtime = folder / name
        runtime.write_text("#!/bin/sh\n")
        runtime.chmod(0o755)
        return folder, runtime

    # ---- KiriKiri ----------------------------------------------------------

    def kirikiri_game(self, xor=False, cipher=False, folder=None):
        """A KiriKiri release: Game.exe beside data.xp3 holding startup.tjs,
        plain, XORed, or in a cipher only its .exe reads."""
        sys.path.insert(0, str(ROOT / "tests"))
        try:
            from test_kirikiri_prep import STARTUP, write_xp3
        finally:
            sys.path.pop(0)
        folder = folder or self.game
        (folder / "Game.exe").write_bytes(b"MZ")
        startup = bytes((i * 167 + 13) % 256 for i in range(4000)) if cipher else STARTUP
        write_xp3(folder / "data.xp3", {"startup.tjs": startup}, xor=xor)

    def kirikiri_runtime(self):
        runtime = self.home / ".local" / "share" / "kirikiri" / "krkrsdl3"
        runtime.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_text("#!/bin/sh\n")
        runtime.chmod(0o755)
        return runtime

    def test_kirikiri_game_runs_on_krkrsdl3_with_its_install_beside(self):
        self.kirikiri_game()
        runtime = self.kirikiri_runtime()
        args = self.recorded_args("--kiri", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(["--ro-bind", str(runtime), "/game/krkrsdl3"], triples)
        self.assertIn(["--ro-bind", str(repo_path("sandbox-kirikiri-prep")),
                       "/game/.sandbox-kirikiri-prep"], triples)
        # The install, outside the overlay, for the prep to see updates.
        self.assertIn(["--ro-bind", str(self.game), "/kirikiri-install"], triples)
        script = next(a for a in args if "sandbox-kirikiri-prep" in a and "exec" in a)
        self.assertIn('--install "$install" -- "$game"', script)
        # A command given after GAMEDIR goes to the engine as it is: no
        # interpreter or executable copy is put in front of it.
        (self.game / "start.sh").write_text("echo\n")
        args = json.loads(self.cli("--kiri", "--headless", self.game, "/game/start.sh").stdout)
        tail = args[len(args) - 1 - args[::-1].index(script):]
        self.assertEqual(tail, [script, "sh", "", "/game/start.sh"])

    def test_kirikiri_game_one_folder_down_runs_from_there(self):
        inner = self.game / "game"
        inner.mkdir()
        self.kirikiri_game(folder=inner)
        for name in ("LELauncher.exe", "LoaderDll.dll", "LocaleEmulator.dll", "le.config"):
            (self.game / name).write_bytes(b"MZ")
        self.kirikiri_runtime()
        args = self.recorded_args("--kiri", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(["--ro-bind", str(self.game), "/kirikiri-install"], triples)
        script = next(a for a in args if "sandbox-kirikiri-prep" in a and "exec" in a)
        self.assertEqual(args[args.index(script):][:3], [script, "sh", "/game"])
        self.env["SANDBOX_KIRIKIRI_PREP"] = str(repo_path("sandbox-kirikiri-prep"))
        def ask(what):
            return subprocess.run(
                ["bash", "-c", '. "$1"; shift; ' + what, "bash", str(repo_path("sandbox-game-lib")),
                 str(self.game)], env=self.env, capture_output=True, text=True, timeout=15).stdout.strip()
        engine = 'resolve_selection "$1"; game_engine "$1" auto; echo "$R_ENGINE"'
        self.assertEqual(ask(engine), "kiri")
        self.assertEqual(ask('resolve_selection "$1/LELauncher.exe"; '
                             'game_engine "$1/LELauncher.exe" auto; echo "$R_ENGINE"'), "kiri")
        # Under Proton, the game's .exe and not Locale Emulator's.
        self.assertEqual(ask('find_exes "$1"'), str(inner / "Game.exe"))
        # Another program at the top is the game, though its name ends the same.
        for name in ("BattleLELauncher.exe", "LELauncher.exe.exe"):
            with self.subTest(name=name):
                other = self.game / name
                other.write_bytes(b"MZ")
                self.assertEqual(ask('find_exes "$1"'), str(other))
                self.assertEqual(ask(engine), "proton")
                other.unlink()
        other = self.game / "LELauncher.exe\nLEProc.exe"
        other.write_bytes(b"MZ")
        self.assertEqual(ask(engine), "proton")
        other.unlink()
        # However the folder is named.
        self.assertEqual(ask('cd "$1"; find_exes .'), "./game/Game.exe")
        self.assertEqual(ask('cd "$1/.."; find_exes "${1##*/}"'),
                         f"{self.game.name}/game/Game.exe")
        # A link the game left in the folder's place is not followed.
        name = self.cli("--print-name", self.game).stdout.strip()
        rw = self.home / "game-sandboxes" / name / "overlay" / "rw"
        shutil.rmtree(rw / "game", ignore_errors=True)
        rw.mkdir(parents=True, exist_ok=True)
        (rw / "game").symlink_to("/tmp")
        result = self.cli("--kiri", "--headless", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("symbolic link", result.stderr)
        (rw / "game").unlink()
        # Two such folders: no telling which.
        (self.game / "other").mkdir()
        self.kirikiri_game(folder=self.game / "other")
        self.assertEqual(ask(engine), "proton")

    def test_kirikiri_runtime_named_on_the_command_line_is_reported_by_name(self):
        self.kirikiri_game()
        result = self.cli("--headless", f"--kiri={self.base}/no-such-krkrsdl3", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"{self.base}/no-such-krkrsdl3", result.stderr)

    def test_kirikiri_game_launches_natively_only_when_krkrsdl3_can_run_it(self):
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for name in ("sandbox-game-lib", "sandbox-godot-pack"):
            (helpers / name).symlink_to(repo_path(name))
        recorded = self.base / "launched"
        notes = self.base / "notes"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        notify = bindir / "notify-send"
        notify.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{notes}"\n')
        notify.chmod(0o755)
        self.env["PATH"] = f"{bindir}:/usr/bin:/bin"
        self.env["SANDBOX_KIRIKIRI_PREP"] = str(repo_path("sandbox-kirikiri-prep"))
        def launch(selection):
            notes.unlink(missing_ok=True)
            self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(selection)
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return recorded.read_text().splitlines(), notes.read_text()
        def engine(selection):
            return subprocess.run(
                ["bash", "-c", '. "$1"; resolve_selection "$2"; game_engine "$2" auto; echo "$R_ENGINE"',
                 "bash", str(repo_path("sandbox-game-lib")), str(selection)],
                env=self.env, capture_output=True, text=True, timeout=15).stdout.strip()
        self.kirikiri_game()
        # Without krkrsdl3: Proton, as before the engine was supported, and a
        # note on how to run it natively.
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, runtime=False):
                args, note = launch(selection)
                self.assertIn("--proton", args)
                self.assertNotIn("--kiri", args)
                self.assertIn("sandbox-get-runtime kirikiri", note)
                self.assertEqual(engine(selection), "proton")
        self.kirikiri_runtime()
        # A saved default for native programs that start Wine is not krkrsdl3's.
        defaults = self.home / ".config" / "sandbox-game" / "defaults"
        defaults.parent.mkdir(parents=True, exist_ok=True)
        defaults.write_text("with_proton=auto\ndotnet=1\n")
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, runtime=True):
                args, note = launch(selection)
                self.assertIn("--kiri", args)
                self.assertNotIn("--proton", args)
                self.assertNotIn("--with-proton", args)
                self.assertEqual(engine(selection), "kiri")
        defaults.unlink()
        # Archives in a cipher only the game's .exe reads stay with Proton,
        # with no note about krkrsdl3.
        self.kirikiri_game(cipher=True)
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection, cipher=True):
                args, note = launch(selection)
                self.assertIn("--proton", args)
                self.assertNotIn("--kiri", args)
                self.assertNotIn("kirikiri", note)
                self.assertEqual(engine(selection), "proton")
        # Locale Emulator selected: the game beside it, or below it.
        (self.game / "LELauncher.exe").write_bytes(b"MZ")
        def runs(program):
            self.assertIn(program, launch(self.game / "LELauncher.exe")[0])
            settings = self.home / ".config" / "sandbox-game" / "defaults"
            settings.write_text("launch_with=proton\n")
            self.assertIn(program, launch(self.game / "LELauncher.exe")[0])
            settings.unlink()
        runs("/game/Game.exe")
        (self.game / "inner").mkdir()
        (self.game / "Game.exe").rename(self.game / "inner" / "Game.exe")
        runs("/game/inner/Game.exe")
        (self.game / "inner" / "Game.exe").rename(self.game / "Game.exe")
        (self.game / "inner").rmdir()
        (self.game / "LELauncher.exe").unlink()
        # An .xp3 a folder down is no KiriKiri game at the top.
        (self.game / "data.xp3").rename(self.game / "Extras.xp3.d")
        (self.game / "Extras").mkdir()
        self.kirikiri_game(folder=self.game / "Extras")
        (self.game / "Extras" / "Game.exe").unlink()
        (self.game / "Extras.xp3.d").unlink()
        args, _ = launch(self.game)
        self.assertIn("--proton", args)
        self.assertEqual(engine(self.game), "proton")
        # A Godot export with its runtime goes to Godot, in the launcher as in
        # game_engine, even with an .xp3 beside it.
        self.kirikiri_game()
        (self.game / "Game.exe").unlink()
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2")
        args, _ = launch(self.game)
        self.assertIn("--godot", args)
        self.assertEqual(engine(self.game), "native")

    def test_godot_windows_export_runs_on_its_runtime(self):
        self.godot_windows_release("4.2.2", pack="upper")
        folder, runtime = self.godot_runtime("4.2.2")
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        overlay = args.index("--overlay")
        runtime_bind = ["--ro-bind", str(runtime), "/game/Game.x86_64"]
        pack_bind = ["--ro-bind", str(self.game / "GAME.PCK"), "/game/Game.pck"]
        self.assertIn(runtime_bind, triples)
        self.assertIn(pack_bind, triples)
        self.assertGreater(triples.index(runtime_bind), overlay)
        self.assertGreater(triples.index(pack_bind), overlay)
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command:], ["/game/Game.x86_64", "/bin/true"])
        # A pack already named exactly as the runtime looks for it needs no
        # second bind: it is there through the overlay.
        (self.game / "GAME.PCK").unlink()
        (self.game / "Game.pck").write_bytes(godot_pack("4.2.2"))
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertFalse([t for t in triples
                          if t[:2] == ["--ro-bind", str(self.game / "Game.pck")]])
        self.assertNotIn(pack_bind, triples)

    def test_godot_windows_export_with_an_embedded_pack_runs_on_its_runtime(self):
        # The pack lives at the end of the .exe, so that is what is bound at
        # the name the runtime looks for: /game/Game.pck.
        self.godot_windows_release("4.4.1", pack="embedded")
        _, runtime = self.godot_runtime("4.4.1")
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(["--ro-bind", str(runtime), "/game/Game.x86_64"], triples)
        self.assertIn(["--ro-bind", str(self.game / "Game.exe"), "/game/Game.pck"],
                      triples)
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command:], ["/game/Game.x86_64", "/bin/true"])

    def test_godot_saves_from_proton_are_bound_where_linux_looks(self):
        # Proton runs kept user:// in the prefix's AppData/Roaming: below
        # Godot/ by default, in the project's own folder with
        # use_custom_user_dir. The native run sees each where Linux keeps it.
        self.godot_windows_release("4.2.2", settings=custom_user_dir("Studio\\Quest."))
        self.godot_runtime("4.2.2")
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        for folder in ("Godot/app_userdata/Other", "Studio/Quest"):
            (roaming / folder).mkdir(parents=True)
            (roaming / folder / "save.dat").write_text("x")
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        share = f"{self.home}/.local/share"
        self.assertIn(["--bind", str(roaming / "Godot"), f"{share}/godot"], triples)
        # 4.2 keeps the trailing period on Linux; Windows drops it.
        self.assertIn(["--bind", str(roaming / "Studio/Quest"), f"{share}/Studio/Quest."], triples)
        # A folder reached through a link is never bound: it could be anywhere.
        outside = self.base / "outside-studio"
        outside.mkdir()
        shutil.rmtree(roaming / "Studio")
        (roaming / "Studio").symlink_to(outside, target_is_directory=True)
        (outside / "Quest").mkdir()
        (outside / "Quest" / "save.dat").write_text("x")
        args = self.recorded_args("--godot", "--headless")
        self.assertNotIn(str(outside / "Quest"), args)
        self.assertNotIn(str(roaming / "Studio/Quest"), args)

    def test_proton_saves_never_hide_a_native_runs_own(self):
        # A game played natively, then once under Proton, then natively
        # again: its native saves stay what it sees, with a note.
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2")
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        native = capture / "home/.local/share/godot"
        native.mkdir(parents=True)
        (native / "native.save").write_text("x")
        (roaming / "Godot").mkdir(parents=True)
        (roaming / "Godot" / "proton.save").write_text("x")
        self.recorded_args("--headless")             # makes the recorder
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "Godot"), json.loads(result.stdout))
        self.assertIn("not shown at ~/.local/share/godot, which holds the native run's own",
                      result.stderr)
        # A Proton run that saved nothing hides nothing and says nothing.
        (roaming / "Godot" / "proton.save").unlink()
        shutil.rmtree(native)
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "Godot"), json.loads(result.stdout))
        self.assertNotIn("Proton run's saves", result.stderr)
        # The empty folder a bind leaves behind is no save of the native run.
        (roaming / "Godot" / "proton.save").write_text("x")
        native.mkdir(parents=True)
        args = self.recorded_args("--godot", "--headless")
        self.assertIn(["--bind", str(roaming / "Godot"), f"{self.home}/.local/share/godot"],
                      [args[i:i + 3] for i in range(len(args))])

    def test_godot_saves_inside_godots_are_not_bound_through_a_link_there(self):
        # A custom folder below godot/ is bound inside the folder bound at
        # ~/.local/share/godot just before it: AppData/Roaming/Godot, which
        # the game wrote under Proton. A link it left there would carry the
        # second bind anywhere in the sandbox -- over /run, say.
        self.godot_windows_release("4.2.2", settings=custom_user_dir("godot/evil"))
        self.godot_runtime("4.2.2")
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        share = f"{self.home}/.local/share"
        (roaming / "Godot").mkdir(parents=True)
        (roaming / "Godot/save.dat").write_text("x")
        (roaming / "godot/evil").mkdir(parents=True)
        (roaming / "godot/evil/save.dat").write_text("x")
        godot = ["--bind", str(roaming / "Godot"), f"{share}/godot"]
        nested = ["--bind", str(roaming / "godot/evil"), f"{share}/godot/evil"]
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(godot, triples)
        self.assertIn(nested, triples)
        self.assertLess(triples.index(godot), triples.index(nested))
        (roaming / "Godot/evil").symlink_to("../../../../run")
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        args = json.loads(result.stdout)
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(godot, triples)
        self.assertNotIn(f"{share}/godot/evil", args)
        self.assertIn("not showing the Proton run's saves at ~/.local/share/godot/evil",
                      result.stderr)
        # A regular file or populated folder at that spot inside the earlier
        # bind's source cannot take a directory bind over it either; an empty
        # mount-point folder left from an earlier run still can.
        (roaming / "Godot/evil").unlink()
        (roaming / "Godot/evil").write_text("file")
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        args = json.loads(result.stdout)
        self.assertIn(godot, [args[i:i + 3] for i in range(len(args))])
        self.assertNotIn(f"{share}/godot/evil", args)
        self.assertIn("already holds files from the earlier bind", result.stderr)
        (roaming / "Godot/evil").unlink()
        (roaming / "Godot/evil").mkdir()
        (roaming / "Godot/evil/existing.dat").write_text("x")
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        args = json.loads(result.stdout)
        self.assertNotIn(f"{share}/godot/evil", args)
        (roaming / "Godot/evil/existing.dat").unlink()
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(godot, triples)
        self.assertIn(nested, triples)

    def test_godot_saves_in_godots_folder_go_where_an_override_says(self):
        # Windows keeps them in Godot/MyGame, a feature override puts them in
        # godot/Other on Linux: that is where the native run must see them.
        settings = custom_user_dir("godot/Other") + [
            ("application/config/custom_user_dir_name.windows", "Godot/MyGame")]
        self.godot_windows_release("4.2.2", settings=settings)
        self.godot_runtime("4.2.2")
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot/MyGame").mkdir(parents=True)
        (roaming / "Godot/MyGame/save.dat").write_text("x")
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        share = f"{self.home}/.local/share"
        self.assertIn(["--bind", str(roaming / "Godot"), f"{share}/godot"], triples)
        self.assertIn(["--bind", str(roaming / "Godot/MyGame"), f"{share}/godot/Other"], triples)

    def test_godot_saves_are_bound_once_at_godots_own_folder(self):
        # A custom folder named godot is where Godot's own saves go on Linux:
        # one bind there, not two over each other.
        self.godot_windows_release("4.2.2", settings=custom_user_dir("godot"))
        self.godot_runtime("4.2.2")
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        for folder in ("Godot", "godot"):
            (roaming / folder).mkdir(parents=True)
            (roaming / folder / "save.dat").write_text("x")
        args = self.recorded_args("--godot", "--headless")
        binds = [args[i:i + 3] for i in range(len(args)) if args[i] == "--bind"]
        self.assertEqual([b for b in binds if b[2] == f"{self.home}/.local/share/godot"],
                         [["--bind", str(roaming / "Godot"), f"{self.home}/.local/share/godot"]])

    def test_proton_saves_need_folders_on_the_way_and_an_open_native_folder(self):
        # A file where a folder belongs on the way to ~/.local/share/godot,
        # even an executable one, is no way there.
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2")
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot").mkdir(parents=True)
        (roaming / "Godot/proton.save").write_text("x")
        self.recorded_args("--headless")             # makes the recorder
        (capture / "home").mkdir(parents=True, exist_ok=True)
        (capture / "home/.local").write_text("#!/bin/sh\n")
        (capture / "home/.local").chmod(0o755)
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "Godot"), json.loads(result.stdout))
        self.assertIn("not showing the Proton run's saves", result.stderr)
        (capture / "home/.local").unlink()
        # Native saves in a folder that cannot be looked into are still
        # saves: never hidden behind the Proton run's.
        native = capture / "home/.local/share/godot"
        native.mkdir(parents=True)
        (native / "native.save").write_text("x")
        native.chmod(0)
        self.addCleanup(native.chmod, 0o755)
        result = self.cli("--headless", "--godot", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "Godot"), json.loads(result.stdout))
        self.assertIn("which holds the native run's own", result.stderr)

    def test_renpy_saves_never_hide_a_native_folder_that_cannot_be_read(self):
        self.renpy_windows_release()
        self.renpy_sdk()
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "RenPy/Game-123").mkdir(parents=True)
        (roaming / "RenPy/Game-123/persistent").write_text("x")
        self.recorded_args("--headless")             # makes the recorder
        native = capture / "home/.renpy"
        (native / "Game-123").mkdir(parents=True)
        (native / "Game-123/persistent").write_text("y")
        native.chmod(0)
        self.addCleanup(native.chmod, 0o755)
        result = self.cli("--headless", "--renpy", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "RenPy"), json.loads(result.stdout))
        self.assertIn("not shown at ~/.renpy", result.stderr)

    def test_renpy_saves_from_proton_are_bound_where_linux_looks(self):
        # Ren'Py keeps persistent data and save copies in %APPDATA%/RenPy on
        # Windows, ~/.renpy on Linux.
        self.renpy_windows_release()
        self.renpy_sdk()
        capture = Path(os.path.realpath(self.home / "game-sandboxes" / "game"))
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "RenPy" / "Game-123").mkdir(parents=True)
        (roaming / "RenPy" / "Game-123" / "persistent").write_text("x")
        bind = ["--bind", str(roaming / "RenPy"), f"{self.home}/.renpy"]
        args = self.recorded_args("--renpy", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertIn(bind, triples)
        self.assertGreater(triples.index(bind), args.index("--overlay"))
        # Not when the native run has its own.
        (capture / "home/.renpy/Game-123").mkdir(parents=True)
        (capture / "home/.renpy/Game-123/persistent").write_text("y")
        result = self.cli("--headless", "--renpy", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "RenPy"), json.loads(result.stdout))
        self.assertIn("not shown at ~/.renpy", result.stderr)
        shutil.rmtree(capture / "home/.renpy")
        # Nor through a link, in the prefix or on the way to ~/.renpy.
        (capture / "home/elsewhere").mkdir()
        (capture / "home/.renpy").symlink_to("elsewhere")
        result = self.cli("--headless", "--renpy", self.game, "/bin/true")
        self.assertNotIn(str(roaming / "RenPy"), json.loads(result.stdout))
        self.assertIn("a symbolic link is on the way there", result.stderr)
        (capture / "home/.renpy").unlink()
        outside = self.base / "outside-renpy"
        (roaming / "RenPy").rename(outside)
        (roaming / "RenPy").symlink_to(outside, target_is_directory=True)
        args = self.recorded_args("--renpy", "--headless")
        self.assertNotIn(str(roaming / "RenPy"), args)
        self.assertNotIn(str(outside), args)

    def test_godot_runtime_selection_and_version_checks(self):
        self.godot_windows_release("4.2.2")
        # No runtime of that version: say where to get it.
        result = self.cli("--headless", "--godot", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no Godot 4.2.2 runtime found", result.stderr)
        self.assertIn("sandbox-get-runtime godot 4.2.2", result.stderr)
        self.assertIn("Godot_v4.2.2-stable_export_templates.tpz", result.stderr)
        self.assertIn("https://github.com/godotengine/godot-builds/releases/tag/4.2.2-stable",
                      result.stderr)
        self.assertIn("unzip -j", result.stderr)
        self.assertIn("templates/version.txt", result.stderr)
        self.assertIn("GODOT_RUNTIME", result.stderr)
        # Another version will not do, named or found.
        old, _ = self.godot_runtime("4.1.3")
        result = self.cli("--headless", "--godot=" + str(old), self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("4.1.3", result.stderr)
        self.assertIn("4.2.2", result.stderr)
        self.assertIn("must match", result.stderr)
        # The version's own runtime, named outright or through the environment.
        folder, runtime = self.godot_runtime("4.2.2")
        args = self.recorded_args("--godot=" + str(folder), "--headless")
        self.assertIn(["--ro-bind", str(runtime), "/game/Game.x86_64"],
                      [args[i:i + 3] for i in range(len(args))])
        self.env["GODOT_RUNTIME"] = str(folder)
        args = self.recorded_args("--godot=" + str(old), "--headless")
        self.assertIn(["--ro-bind", str(runtime), "/game/Game.x86_64"],
                      [args[i:i + 3] for i in range(len(args))])
        self.env.pop("GODOT_RUNTIME")
        # A runtime file whose name and folder say no version runs with a note.
        loose = self.base / "linux_release.x86_64"
        loose.write_text("#!/bin/sh\n")
        loose.chmod(0o755)
        self.recorded_args("--headless")          # makes the recorder
        result = self.cli("--headless", "--godot=" + str(loose), self.game, "/bin/true")
        self.assertIn("no readable version", result.stderr)
        args = json.loads(result.stdout)
        self.assertIn(["--ro-bind", str(loose), "/game/Game.x86_64"],
                      [args[i:i + 3] for i in range(len(args))])
        # But it still has to be an executable regular file.
        loose.chmod(0o644)
        result = self.cli("--headless", "--godot=" + str(loose), self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("executable", result.stderr)

    def test_godot_runtime_version_is_read_through_a_symlink_to_a_template(self):
        self.godot_windows_release("4.4.1")
        _, runtime = self.godot_runtime("4.2.2")
        linked = self.base / "linked-runtime"
        linked.symlink_to(runtime)
        result = self.cli("--headless", "--godot=" + str(linked), self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("4.2.2", result.stderr)
        self.assertIn("4.4.1", result.stderr)
        self.assertIn("must match", result.stderr)
        # The same link is the right runtime for a game of that version.
        self.godot_windows_release("4.2.2")
        args = self.recorded_args("--godot=" + str(linked), "--headless")
        self.assertIn(["--ro-bind", str(runtime), "/game/Game.x86_64"],
                      [args[i:i + 3] for i in range(len(args))])

    def test_godot_runtime_version_comes_from_the_file_not_the_link_name(self):
        # The link's name claims 4.4.1; the 4.2.2 template it leads to does not.
        self.godot_windows_release("4.4.1")
        _, runtime = self.godot_runtime("4.2.2")
        linked = self.base / "Godot_v4.4.1-stable_linux.x86_64"
        linked.symlink_to(runtime)
        result = self.cli("--headless", "--godot=" + str(linked), self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("4.2.2", result.stderr)
        self.assertIn("4.4.1", result.stderr)
        self.assertIn("must match", result.stderr)

    def test_godot_takes_a_runtime_from_a_folder_templates(self):
        self.godot_windows_release("4.2.2")
        root = self.base / "godot-custom"
        templates = root / "templates"
        templates.mkdir(parents=True)
        (templates / "version.txt").write_text("4.2.2.stable\n")
        name = "linux_release.arm64" if os.uname().machine in ("aarch64", "arm64") \
            else "linux_release.x86_64"
        runtime = templates / name
        runtime.write_text("#!/bin/sh\n")
        runtime.chmod(0o755)
        args = self.recorded_args("--godot=" + str(root), "--headless")
        self.assertIn(["--ro-bind", str(runtime), "/game/Game.x86_64"],
                      [args[i:i + 3] for i in range(len(args))])

    def test_godot_display_flag_follows_the_mode_and_version(self):
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2")
        args = self.recorded_args("--godot", "--headless")
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command + 1:], ["/bin/true"])
        args = self.recorded_args("--godot")
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command + 1:command + 3], ["--display-driver", "x11"])
        # Before 4.3 there is no Wayland driver: --wayland gives way to the
        # private Xwayland, as for an old Ren'Py build.
        result = self.cli("--godot", "--wayland", self.game, "/bin/true")
        self.assertIn("Godot before 4.3", result.stderr)
        args = json.loads(result.stdout)
        self.assertIn("gamescope", args)
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command + 1:command + 3], ["--display-driver", "x11"])
        # 4.3 and later ask for Wayland themselves; headless asks for neither.
        self.godot_windows_release("4.3.0")
        self.godot_runtime("4.3.0")
        args = self.recorded_args("--godot", "--wayland")
        self.assertNotIn("gamescope", args)
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command + 1:command + 3], ["--display-driver", "wayland"])
        args = self.recorded_args("--godot", "--headless")
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command + 1:], ["/bin/true"])
        # 3.x has no display-driver option.
        self.godot_windows_release("3.6.0")
        self.godot_runtime("3.6.0")
        args = self.recorded_args("--godot")
        command = len(args) - 1 - args[::-1].index("/game/Game.x86_64")
        self.assertEqual(args[command + 1:], ["/bin/true"])

    def test_godot_before_4_3_still_refuses_wayland_with_headless_or_host_x11(self):
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2")
        for options, message in (
                (("--wayland", "--headless"),
                 "--headless cannot be combined with display options"),
                (("--wayland", "--host-x11"),
                 "--host-x11 cannot be combined with --gamescope or --wayland")):
            result = self.cli(*options, "--godot", self.game, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message, result.stderr)
            self.assertNotIn("private Xwayland instead of --wayland", result.stderr)

    def test_godot_before_4_3_offers_x11_only(self):
        game = self.base / "games" / "OldGodot"
        game.mkdir(parents=True)
        (game / "Spark.exe").write_bytes(b"MZ")
        (game / "Spark.pck").write_bytes(godot_pack("4.2.2"))
        self.godot_runtime("4.2.2")
        combos, _ = self.preferences([], game)
        all_four = ["Native Wayland", "Native Wayland, in gamescope",
                    "X11, in gamescope (private Xwayland)",
                    "Host X11 (other X apps can watch and control it)"]
        self.assertEqual(sorted(combos["Display"]), sorted(all_four[2:]))
        self.assertNotIn("Proton version", combos)

    def test_godot_saves_follow_a_real_proton_prefix_only(self):
        self.godot_windows_release("4.3.0")
        self.godot_runtime("4.3.0")
        prefix = (self.home / "game-sandboxes" / "game" / "compat" / "pfx"
                  / "drive_c" / "users" / "steamuser" / "AppData" / "Roaming" / "Godot")
        prefix.mkdir(parents=True)
        (prefix / "save.dat").write_text("x")
        target = str(self.home / ".local" / "share" / "godot")
        args = self.recorded_args("--godot", "--headless")
        self.assertIn(["--bind", str(prefix), target],
                      [args[i:i + 3] for i in range(len(args))])
        # A link anywhere in that path could name anything on the host.
        outside = self.base / "elsewhere"
        prefix.rename(outside)
        prefix.symlink_to(outside)
        args = self.recorded_args("--godot", "--headless")
        self.assertFalse([t for t in (args[i:i + 3] for i in range(len(args)))
                          if len(t) == 3 and t[0] == "--bind" and t[2] == target])
        self.assertNotIn(str(prefix), args)
        self.assertNotIn(str(outside), args)
        # So could one higher up, which the folder's own look does not see.
        prefix.unlink()
        roaming = prefix.parent
        elsewhere = self.base / "elsewhere-roaming"
        roaming.rename(elsewhere)
        roaming.symlink_to(elsewhere)
        (elsewhere / "Godot").mkdir()
        (elsewhere / "Godot" / "save.dat").write_text("x")
        args = self.recorded_args("--godot", "--headless")
        self.assertFalse([t for t in (args[i:i + 3] for i in range(len(args)))
                          if len(t) == 3 and t[0] == "--bind" and t[2] == target])

    def test_godot_file_names_cannot_name_a_pack_outside_the_game(self):
        # A file name with newlines in it once added its own lines to what
        # sandbox-godot-pack said: pack=leak, a link out of the game folder,
        # bound into the sandbox from the host's side.
        self.godot_windows_release("4.4.1", pack="embedded")
        self.godot_runtime("4.4.1")
        self.recorded_args("--godot", "--headless")     # bwrap now records
        outside = self.base / "host-secrets"
        outside.mkdir()
        (self.game / "leak").symlink_to(outside, target_is_directory=True)
        (self.game / "a\nunsupported=\npack=leak\nb.dll").write_bytes(b"MZ")
        result = self.cli("--headless", "--godot", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("--proton", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn(str(outside), result.stdout)
        self.assertNotIn(str(self.game / "leak"), result.stdout)

    def test_binds_into_the_game_home_and_folder_follow_no_link(self):
        # bwrap follows links in a destination: one the game left in its home
        # or in /game would put the mount anywhere in the sandbox -- over
        # /run, where sandbox-attach's socket goes, or over /etc.
        self.godot_windows_release("4.3.0", pack="upper")   # bound at /game/Game.pck
        self.godot_runtime("4.3.0")
        capture = self.home / "game-sandboxes" / "game"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot").mkdir(parents=True)
        (roaming / "Godot" / "save.dat").write_text("x")
        share = capture / "home" / ".local" / "share"
        share.mkdir(parents=True)
        (share / "godot").symlink_to("../../../../run")
        args = self.recorded_args("--godot", "--headless")
        triples = [args[i:i + 3] for i in range(len(args))]
        self.assertFalse([t for t in triples if t[0] == "--bind" and t[1] == str(roaming / "Godot")])
        (share / "godot").unlink()
        (capture / "home" / ".local").rename(capture / "home" / "elsewhere")
        (capture / "home" / ".local").symlink_to("elsewhere")
        args = self.recorded_args("--godot", "--headless")
        self.assertFalse([t for t in (args[i:i + 3] for i in range(len(args)))
                          if t[0] == "--bind" and t[1] == str(roaming / "Godot")])
        (capture / "home" / ".local").unlink()
        (capture / "home" / "elsewhere").rename(capture / "home" / ".local")
        args = self.recorded_args("--godot", "--headless")
        self.assertIn(["--bind", str(roaming / "Godot"), f"{self.home}/.local/share/godot"],
                      [args[i:i + 3] for i in range(len(args))])
        # The runtime and the pack go to /game: a link there, in what the game
        # wrote or in the game folder itself, stops the launch.
        for where in (capture / "overlay" / "rw", self.game):
            for name in ("Game.x86_64", "Game.pck"):
                with self.subTest(where=where.name, name=name):
                    (where / name).unlink(missing_ok=True)
                    (where / name).symlink_to("../tmp/pwn")
                    result = self.cli("--headless", "--godot", self.game, "/bin/true", check=False)
                    self.assertNotEqual(result.returncode, 0, result.stdout[:200])
                    self.assertEqual(result.stdout, "")
                    self.assertIn("symbolic link", result.stderr)
                    (where / name).unlink()

    def test_renpy_binds_follow_no_link_and_names_stay_names(self):
        self.renpy_windows_release()
        self.renpy_sdk()
        self.recorded_args("--renpy", "--headless")
        capture = self.home / "game-sandboxes" / "game"
        rw = capture / "overlay" / "rw"
        for target in (rw / "Game.sh", rw / "lib", self.game / "Game.sh"):
            with self.subTest(target=str(target.relative_to(self.base))):
                target.symlink_to("../tmp")
                result = self.cli("--headless", "--renpy", self.game, "/bin/true", check=False)
                self.assertNotEqual(result.returncode, 0, result.stdout[:200])
                self.assertEqual(result.stdout, "")
                self.assertIn("symbolic link", result.stderr)
                target.unlink()
        # NAME.py beside NAME.exe names the files bound in: never .. or nothing.
        for name in ("Game.py", "Game.exe", "Game-32.exe"):
            (self.game / name).unlink()
        for name in ("..", ""):
            (self.game / f"{name}.py").write_text("")
            (self.game / f"{name}.exe").write_bytes(b"MZ")
        result = self.cli("--headless", "--renpy", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_godot_refusals(self):
        self.godot_windows_release("4.2.2")
        (self.game / "extra.dll").write_bytes(b"MZ")
        result = self.cli("--headless", "--godot", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("extra.dll", result.stderr)
        self.assertIn("--proton", result.stderr)
        (self.game / "extra.dll").unlink()
        # It is only for a Windows-only export, not one with a Linux launcher.
        (self.game / "Game.sh").write_text("#!/bin/sh\n")
        result = self.cli("--headless", "--godot", self.game, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Windows only", result.stderr)
        (self.game / "Game.sh").unlink()
        for other in ("--proton", "--mkxp", "--pgmmv", "--renpy"):
            result = self.cli("--godot", other, self.game, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("mutually exclusive", result.stderr)

    def test_pgmmv_writes_stay_in_the_sandbox(self):
        bundle = self.base / "player bundle"
        (bundle / "bin").mkdir(parents=True)
        player = bundle / "bin" / "pgmmv-player"
        player.write_text('#!/bin/sh -e\n'
                          'test "$1" = --game-dir=/game\n'
                          'test "$(pwd)" = /game\n'
                          'test ! -w /pgmmv/bin/pgmmv-player\n'
                          'printf log > action_log.txt\n'
                          'mkdir -p "$XDG_DATA_HOME/pgmmv-player/game/save"\n'
                          'printf save > "$XDG_DATA_HOME/pgmmv-player/game/save/slot1"\n')
        player.chmod(0o755)
        self.cli("--headless", "--pgmmv=" + str(bundle), self.game)
        self.assertFalse((self.game / "action_log.txt").exists())
        capture = self.home / "game-sandboxes" / "game"
        self.assertEqual((capture / "overlay/rw" / "action_log.txt").read_text(), "log")
        self.assertEqual((capture / "home" / ".local" / "share" / "pgmmv-player" /
                          "game" / "save" / "slot1").read_text(), "save")

    def test_mkxp_config_keeps_the_runtimes_settings(self):
        # However the runtime's mkxp.json is laid out -- here on one line,
        # after a comment with a brace in it -- its settings carry over into
        # the game's, with gameFolder added.
        mkxp = self.base / "mkxp-z"
        mkxp.mkdir()
        (mkxp / "mkxp-z").write_text("#!/bin/sh\n")
        (mkxp / "mkxp-z").chmod(0o755)
        (mkxp / "mkxp.json").write_text(
            '// the runtime config {\n'
            '{"rgssVersion": 3, "fontSub": ["Arial>Liberation Sans"], "RTP": ["/rtp"]}\n')
        self.recorded_args("--mkxp=" + str(mkxp))
        config = (self.home / "game-sandboxes" / "game" / "mkxp.json").read_text()
        for setting in ('"rgssVersion": 3', '"fontSub"', '"RTP"', '"gameFolder": "/game"'):
            self.assertIn(setting, config)
        self.assertTrue(config.startswith("// the runtime config {\n{\n"), config)

    def test_proton_wayland_does_not_fall_back_to_host_x(self):
        proton = self.base / "proton"
        proton.mkdir()
        binary = proton / "proton"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        args = self.recorded_args("--wayland", "--proton=" + str(proton))
        self.assertNotIn("DISPLAY", args)
        self.assertNotIn("/tmp/.Xauthority", args)
        self.assertIn("STEAM_COMPAT_CONFIG", args)
        self.assertNotIn("SDL_APP_ID", args)
        self.assertNotIn("SDL_VIDEO_WAYLAND_WMCLASS", args)

    def test_proton_is_an_overlay_the_game_can_write_to(self):
        # Valve's Proton locks dist.lock in its own folder before it starts
        # anything; the writes must stay out of the install itself.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        args = self.recorded_args("--proton=" + str(proton))
        i = args.index("--tmp-overlay")
        self.assertEqual(args[i - 2:i + 2],
                         ["--overlay-src", str(proton), "--tmp-overlay", "/proton"])
        self.assertNotIn("--ro-bind", [args[j - 1] for j, a in enumerate(args) if a == "/proton"])
        # Landlock must let Proton write there too.
        landlock = args[args.index("/run/sandbox-landlock", i):]
        self.assertEqual(landlock[landlock.index("/proton") - 1], "--rw")

    def test_mod_loaders_prefer_the_games_dlls_unless_told_otherwise(self):
        # BepInEx's winhttp.dll and the like only load when Wine takes the
        # game's copy over its own. An explicit WINEDLLOVERRIDES comes after,
        # since Wine gives the last entry for a DLL the say.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        mods = "winhttp,version,winmm,dinput8,dsound,dwmapi=n,b"
        def overrides(*options):
            args = self.recorded_args("--proton=" + str(proton), *options)
            return self.env_values(args, "WINEDLLOVERRIDES")
        self.assertEqual(overrides(), [])
        self.assertEqual(overrides("--mod-loaders"), [mods])
        self.assertEqual(overrides("--mod-loaders", "--env", "WINEDLLOVERRIDES=winhttp=b"),
                         [mods, mods + ";winhttp=b"])
        result = self.cli("--headless", "--mod-loaders", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs --proton", result.stderr)

    def test_proton_starts_programs_as_non_steam_unless_asked(self):
        # Through steam.exe, Wine passes for a running Steam client, and a
        # launcher that can sign in through Steam offers only a login that
        # cannot work here. UMU_ID selects umu's non-Steam start in the builds
        # that have it; --steam keeps steam.exe, and --env still has the last say.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        def umu_ids(*options):
            args = self.recorded_args("--proton=" + str(proton), *options)
            return self.env_values(args, "UMU_ID")
        self.assertEqual(umu_ids(), ["umu-default"])
        self.assertEqual(umu_ids("--steam"), [])
        self.assertEqual(umu_ids("--env", "UMU_ID=umu-123"), ["umu-default", "umu-123"])
        self.assertNotIn("UMU_ID", self.recorded_args())

    def test_proton_windows_are_named_after_the_sandbox(self):
        # Proton's Wine gives every window the app ID steam_proton unless
        # WINE_WMCLASS names one; the manager's shortcuts expect steam_app_NAME.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        def classes(*options):
            args = self.recorded_args("--proton=" + str(proton), "--name", "named", *options)
            return self.env_values(args, "WINE_WMCLASS")
        self.assertEqual(classes(), ["named"])
        self.assertEqual(classes("--env", "WINE_WMCLASS=mine"), ["named", "mine"])
        self.assertNotIn("WINE_WMCLASS", self.recorded_args())

    def test_hide_tray_sets_and_takes_back_wines_tray_window_setting(self):
        # With no tray to dock into, Wine's explorer shows tray icons in a
        # window of its own unless the prefix says ShowSystray=0. The setting
        # puts that in while nothing runs, and turning it off takes back only
        # a value it put there.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        def launch(*options):
            return self.cli("--headless", "--proton=" + str(proton), "--name", "tray", *options,
                            self.game, "/game/game.exe")
        capture = self.home / "game-sandboxes" / "tray"
        user_reg, marker = capture / "compat" / "pfx" / "user.reg", capture / "tray-hidden"
        # No prefix yet: nothing to write, and nothing claimed.
        launch("--hide-tray")
        self.assertFalse(marker.exists())
        user_reg.parent.mkdir(parents=True)
        explorer = '[Software\\\\Wine\\\\Explorer] 1700000000\n#time=1d\n"Desktop"="Default"\n'
        before = ("WINE REGISTRY Version 2\n;; All keys relative to \\\\User\\\\S-1-5-21-0-0-0-1000\n\n"
                  '[Software\\\\Wine] 1700000000\n"A"="b"\n\n' + explorer +
                  '\n[Software\\\\Wine\\\\Explorer\\\\Desktops] 1700000000\n"ShowSystray"=dword:00000001\n')
        user_reg.write_text(before)
        launch("--hide-tray")
        hidden = before.replace(explorer, explorer.replace("#time=1d\n", '#time=1d\n"ShowSystray"=dword:00000000\n'))
        self.assertEqual(user_reg.read_text(), hidden)
        self.assertTrue(marker.exists())
        launch("--hide-tray")
        self.assertEqual(user_reg.read_text(), hidden)
        launch()
        self.assertEqual(user_reg.read_text(), before)
        self.assertFalse(marker.exists())
        # One the user set some other way is theirs to keep.
        user_reg.write_text(hidden)
        launch()
        self.assertEqual(user_reg.read_text(), hidden)
        # A prefix without the key gets one.
        user_reg.write_text("WINE REGISTRY Version 2\n\n[Software\\\\Wine] 1\n")
        launch("--hide-tray")
        self.assertRegex(user_reg.read_text(), r'\n\n\[Software\\\\Wine\\\\Explorer\] \d+\n"ShowSystray"=dword:00000000\n$')
        # The prefix is the game's: nothing is written through a link it left.
        victim = self.base / "victim.reg"
        victim.write_text(before)
        user_reg.unlink()
        user_reg.symlink_to(victim)
        launch("--hide-tray")
        self.assertEqual(victim.read_text(), before)
        result = self.cli("--headless", "--hide-tray", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs --proton", result.stderr)

    def test_wine_leaves_gnutls_a_default_priority(self):
        # Wine empties GnuTLS's system priority file unless one is set; where
        # GnuTLS defaults to @SYSTEM that left GStreamer's HTTPS, through GLib,
        # without ciphers. GLib gets NORMAL by name; the file stays Wine's,
        # since any other one makes Wine's schannel give up its own priorities.
        cli = shutil.which("gnutls-cli")
        if not cli:
            self.skipTest("gnutls-cli is not installed")
        proton = self.base / "GE-Test"
        (proton / "files" / "bin").mkdir(parents=True)
        for f in (proton / "proton", proton / "files" / "bin" / "wine"):
            f.write_text("#!/bin/sh\n")
            f.chmod(0o755)
        self.env["PROTON_DIR"] = str(proton)
        # As Wine's crypt32 does: /dev/null, unless something is set already.
        script = ('echo "${GNUTLS_SYSTEM_PRIORITY_FILE-unset}"; '
                  'export GNUTLS_SYSTEM_PRIORITY_FILE="${GNUTLS_SYSTEM_PRIORITY_FILE:-/dev/null}"; '
                  'gnutls-cli --priority "$G_TLS_GNUTLS_PRIORITY" --list | grep "^Protocols"')
        out = self.run_guest(script, "--with-proton").stdout.splitlines()
        self.assertEqual(out[0], "unset")
        self.assertIn("VERS-TLS1.2", out[1])
        self.assertEqual(self.run_guest('echo "${G_TLS_GNUTLS_PRIORITY-unset}"').stdout.strip(), "unset")

    def test_proton_finds_this_systems_gstreamer_plugins_first(self):
        # Proton's own plugins are built for Steam's runtime and some cannot
        # load outside it; the system's come first, including when a native
        # launcher starts Wine directly instead of using Proton's script.
        proton = self.base / "proton"
        (proton / "files" / "bin").mkdir(parents=True)
        for f in (proton / "proton", proton / "files" / "bin" / "wine"):
            f.write_text("#!/bin/sh\nexit 0\n")
            f.chmod(0o755)
        found = [d for d in ("/usr/lib64/gstreamer-1.0", "/usr/lib/x86_64-linux-gnu/gstreamer-1.0",
                             "/usr/lib/gstreamer-1.0", "/usr/lib32/gstreamer-1.0",
                             "/usr/lib/i386-linux-gnu/gstreamer-1.0") if os.path.isdir(d)]
        for mode in ("--proton=", "--with-proton="):
            with self.subTest(mode=mode):
                args = self.recorded_args(mode + str(proton))
                values = [args[i + 2] for i, a in enumerate(args)
                          if a == "--setenv" and args[i + 1] == "GST_PLUGIN_PATH_1_0"]
                self.assertEqual(values, [":".join(found)] if found else [])
                args = self.recorded_args(mode + str(proton), "--env", "GST_PLUGIN_PATH_1_0=/game/plugins")
                values = self.env_values(args, "GST_PLUGIN_PATH_1_0")
                self.assertEqual(values[-1], "/game/plugins")
        self.assertNotIn("GST_PLUGIN_PATH_1_0", self.recorded_args())
        result = self.cli("--headless", "--steam", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs --proton", result.stderr)

    def test_proton_sandbox_lasts_until_wine_is_done(self):
        # A launcher that starts the game and is then closed ends proton run;
        # the sandbox waits for Wine's last program, and keeps Proton's status.
        proton = self.base / "proton"
        (proton / "files" / "bin").mkdir(parents=True)
        (proton / "proton").write_text(
            '#!/bin/sh\n'
            '( sleep 1; echo game >> "$HOME/order"; : > /tmp/game-done ) &\n'
            'echo launcher >> "$HOME/order"\n'
            'exit 3\n')
        (proton / "files" / "bin" / "wineserver").write_text(
            '#!/bin/sh\n'
            'while [ ! -e /tmp/game-done ]; do sleep 0.1; done\n'
            'echo "wineserver $1 $WINEPREFIX" >> "$HOME/order"\n')
        for f in (proton / "proton", proton / "files" / "bin" / "wineserver"):
            f.chmod(0o755)
        result = self.cli("--headless", "--proton=" + str(proton), "--name", "wine-lasts",
                          self.game, "/game/game.exe", check=False)
        self.assertEqual(result.returncode, 3, result.stderr)
        order = (self.home / "game-sandboxes" / "wine-lasts" / "home" / "order").read_text().split("\n")
        self.assertEqual(order[:3], ["launcher", "game", "wineserver -w /compat/pfx"])

    def test_damaged_registry_comes_back_from_the_last_whole_copy(self):
        # wineserver never syncs its registry saves: a crash soon after one can
        # leave system.reg and user.reg empty, and Wine then refuses the prefix.
        proton = self.base / "proton"
        proton.mkdir()
        def launch(script):
            (proton / "proton").write_text("#!/bin/sh\n" + script)
            (proton / "proton").chmod(0o755)
            return self.cli("--headless", "--proton=" + str(proton), "--name", "registry",
                            self.game, "/game/game.exe")
        capture = self.home / "game-sandboxes" / "registry"
        pfx, copies = capture / "compat" / "pfx", capture / "registry-backup"
        whole = {f: f"WINE REGISTRY Version 2\n;; {f}\n" for f in ("system.reg", "user.reg", "userdef.reg")}
        launch("mkdir -p /compat/pfx\n"
               'for f in system user userdef; do printf "WINE REGISTRY Version 2\\n;; %s.reg\\n" $f'
               " > /compat/pfx/$f.reg; done\n")
        for f, text in whole.items():
            self.assertEqual((copies / f).read_text(), text)
        # A crash right after a save: the renamed files never got their data.
        (pfx / "system.reg").write_bytes(b"")
        (pfx / "user.reg").write_bytes(b"")
        result = launch('cat /compat/pfx/system.reg /compat/pfx/user.reg > "$HOME/seen"\n')
        self.assertEqual((capture / "home" / "seen").read_text(), whole["system.reg"] + whole["user.reg"])
        self.assertIn("system.reg was damaged", result.stderr)
        self.assertIn("user.reg was damaged", result.stderr)
        self.assertNotIn("userdef.reg was damaged", result.stderr)
        self.assertEqual((pfx / "system.reg.damaged").read_bytes(), b"")

        # The prefix is the game's to write in: a link it leaves there takes no
        # host file into the copies, and nothing is written through one.
        secret = self.base / "secret"
        secret.write_text("WINE REGISTRY Version 2\n;; host secret\n")
        victim = self.base / "victim"
        victim.write_bytes(b"")
        launch(f"ln -sf {secret} /compat/pfx/system.reg\nln -sf {victim} /compat/pfx/user.reg\n")
        launch("")
        self.assertEqual((copies / "system.reg").read_text(), whole["system.reg"])
        self.assertEqual(victim.read_bytes(), b"")
        host_dir = self.base / "elsewhere"
        host_dir.mkdir()
        (host_dir / "system.reg").write_bytes(b"")
        launch(f"rm -rf /compat/pfx\nln -s {host_dir} /compat/pfx\n")
        launch("")
        self.assertEqual((host_dir / "system.reg").read_bytes(), b"")
        self.assertEqual(sorted(p.name for p in host_dir.iterdir()), ["system.reg"])

        # A prefix made again is a new one: the old one's copies are not its.
        (capture / "compat" / "pfx").unlink()
        launch("mkdir /compat/pfx\n: > /compat/pfx/system.reg\n")
        launch("")
        self.assertEqual((pfx / "system.reg").read_bytes(), b"")
        self.assertFalse((copies / "system.reg").exists())

    def test_ntsync_only_for_proton(self):
        # A young driver: Wine's thread synchronisation needs it, nothing else.
        proton = self.base / "proton"
        proton.mkdir()
        binary = proton / "proton"
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o755)
        args = self.recorded_args("--proton=" + str(proton))
        i = args.index("/dev/ntsync")
        self.assertEqual(args[i - 1:i + 2], ["--dev-bind-try", "/dev/ntsync", "/dev/ntsync"])
        self.assertNotIn("/dev/ntsync", self.recorded_args())

    def test_private_hosts_file_is_the_games_alone(self):
        host = Path("/etc/hosts").read_text() if Path("/etc/hosts").exists() else ""
        out = self.run_guest(
            'cat /etc/hosts; echo ---; getent ahosts lobby.example; echo ---; '
            '{ echo x >> /etc/hosts; } 2>/dev/null && echo wrote || echo refused; '
            'command -v pkexec || true',
            "--add-host", "10.0.50.105 lobby.example other.example",
            "--add-host", "255.255.221.21 sentry.io").stdout
        hosts, lookup, rest = out.split("---\n")
        # Configured entries lead the private file.
        self.assertEqual(hosts.splitlines()[1:3], ["10.0.50.105 lobby.example other.example",
                                                   "255.255.221.21 sentry.io"])
        self.assertEqual({line.split()[0] for line in lookup.splitlines()}, {"10.0.50.105"})
        self.assertIn("refused", rest)
        self.assertNotIn("/run/sandbox-bin", rest)
        self.assertEqual(Path("/etc/hosts").read_text() if Path("/etc/hosts").exists() else "", host)
        self.assertFalse((self.home / "game-sandboxes" / "game" / "hosts").exists())
        # Without --hosts, the host's own.
        self.assertEqual(self.run_guest("cat /etc/hosts").stdout, host)

    def test_private_hosts_remove_inherited_conflicts_and_keep_other_aliases(self):
        fixture = self.base / "inherited-hosts"
        fixture.write_text("127.0.0.1 localhost\n"
                           "192.0.2.10 Lobby.Example kept.example # keep this comment\n"
                           "2001:db8::10 lobby.example ipv6-kept.example\n"
                           "192.0.2.11 lobby.example # no aliases left\n"
                           "# lobby.example in a comment\n")
        probe = ('cat /etc/hosts; echo ---; python3 -c \'import json, socket; '
                 'print(json.dumps({n: sorted({a[4][0] for a in socket.getaddrinfo(n, 80)}) '
                 'for n in ("lobby.example", "kept.example", "ipv6-kept.example")}))\'')
        for writable in (False, True):
            with self.subTest(writable=writable):
                options = ["--hosts-writable"] if writable else []
                args = ["bwrap", "--dev-bind", "/", "/", "--ro-bind", str(fixture), "/etc/hosts",
                        str(repo_path("sandbox-game")), "--headless", *options,
                        "--add-host", "10.0.50.105 lobby.example", str(self.game), "/bin/sh", "-ec", probe]
                result = subprocess.run(args, env=self.env, stdin=subprocess.DEVNULL,
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                hosts, lookups = result.stdout.split("---\n")
                self.assertEqual(json.loads(lookups), {"lobby.example": ["10.0.50.105"],
                                                     "kept.example": ["192.0.2.10"],
                                                     "ipv6-kept.example": ["2001:db8::10"]})
                self.assertIn("192.0.2.10 kept.example # keep this comment\n", hosts)
                self.assertIn("# no aliases left\n", hosts)
                self.assertIn("# lobby.example in a comment\n", hosts)
                if writable:
                    kept = self.home / "game-sandboxes" / "game" / "hosts"
                    with kept.open("a") as f:
                        f.write("192.0.2.20 LOBBY.EXAMPLE edited.example\n")
                    updated = self.run_guest(probe, "--hosts-writable", "--add-host",
                                             "10.0.50.106 lobby.example").stdout
                    hosts, lookups = updated.split("---\n")
                    self.assertEqual(json.loads(lookups)["lobby.example"], ["10.0.50.106"])
                    self.assertIn("192.0.2.20 edited.example\n", hosts)

    def test_writable_hosts_file_keeps_the_games_edits(self):
        host = Path("/etc/hosts").read_text() if Path("/etc/hosts").exists() else ""
        # What a launcher that edits /etc/hosts through pkexec does.
        self.run_guest('cp /etc/hosts /tmp/new; echo "10.9.9.9 app.example" >> /tmp/new; '
                       'pkexec --disable-internal-agent cp /tmp/new /etc/hosts',
                       "--hosts-writable", "--add-host", "10.0.50.105 lobby.example")
        kept = self.home / "game-sandboxes" / "game" / "hosts"
        self.assertIn("10.9.9.9 app.example", kept.read_text())
        # Next time the preferences' entries are rewritten, and the game's stay.
        out = self.run_guest("cat /etc/hosts", "--hosts-writable",
                             "--add-host", "10.0.50.106 lobby.example").stdout
        self.assertEqual(out.splitlines()[1], "10.0.50.106 lobby.example")
        self.assertIn("10.9.9.9 app.example", out.splitlines())
        self.assertNotIn("10.0.50.105", out)
        self.assertEqual(out.count("# sandbox-game: end"), 1)
        self.assertEqual(Path("/etc/hosts").read_text() if Path("/etc/hosts").exists() else "", host)
        # And with no entries left, none of the block.
        out = self.run_guest("cat /etc/hosts", "--hosts-writable").stdout
        self.assertNotIn("sandbox-game", out)
        self.assertIn("10.9.9.9 app.example", out.splitlines())

    def test_dotnet_runtime_only_when_asked(self):
        def install(root):
            (root / "host" / "fxr" / "10.0.12").mkdir(parents=True)
            (root / "shared" / "Microsoft.NETCore.App" / "10.0.12").mkdir(parents=True)
            return root
        script = ('echo "${DOTNET_ROOT-unset} $PATH"; ls /dotnet/host/fxr 2>&1 || true; '
                  '{ touch /dotnet/x; } 2>/dev/null && echo writable || true')
        out = self.run_guest(script, f"--dotnet={install(self.base / 'dotnet')}").stdout.splitlines()
        self.assertEqual(out[:2], ["/dotnet /usr/bin:/bin:/dotnet", "10.0.12"])
        self.assertNotIn("writable", out)
        out = self.run_guest(script).stdout
        self.assertTrue(out.startswith("unset /usr/bin:/bin\n"), out)
        self.assertNotIn("10.0.12", out)
        # Found in ~/.dotnet, where a user's install usually is -- unless the
        # machine has one of its own, which is looked for first.
        install(self.home / ".dotnet")
        if not any(Path(p).exists() for p in ("/etc/dotnet", "/usr/share/dotnet", "/usr/lib64/dotnet",
                                              "/usr/lib/dotnet", "/opt/dotnet")):
            self.assertIn("10.0.12", self.run_guest(script, "--dotnet").stdout)
        result = self.cli("--headless", f"--dotnet={self.base}", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no .NET runtime at", result.stderr)

    def test_native_programs_can_be_given_proton(self):
        proton = self.base / "GE-Test"
        (proton / "files" / "bin").mkdir(parents=True)
        for f in (proton / "proton", proton / "files" / "bin" / "wine"):
            f.write_text("#!/bin/sh\n")
            f.chmod(0o755)
        self.env["PROTON_DIR"] = str(proton)
        script = ('test -x /proton/files/bin/wine && echo found; '
                  '{ touch /proton/x; } 2>/dev/null && echo writable || true; pwd')
        result = self.run_guest(script, "--with-proton")
        self.assertEqual(result.stdout.splitlines(), ["found", "/game"])
        self.assertIn("its Wine is /proton/files/bin/wine", result.stderr)
        self.assertNotIn("found", self.run_guest(script).stdout)
        self.assertIn("/dev/ntsync", self.recorded_args("--with-proton"))
        refused = self.cli("--headless", "--with-proton", "--proton", self.game, "game.exe", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--proton already", refused.stderr)

    def test_native_proton_finds_its_separate_builtin_dlls(self):
        proton = self.base / "GE-Test"
        (proton / "files" / "bin").mkdir(parents=True)
        for f in (proton / "proton", proton / "files" / "bin" / "wine"):
            f.write_text("#!/bin/sh\n")
            f.chmod(0o755)
        for d in ("vkd3d", "wine"):
            (proton / "files" / "lib" / d).mkdir(parents=True)
        self.env["PROTON_DIR"] = str(proton)
        probe = 'printf "%s\\n" "${WINEDLLPATH-unset}"'
        expected = "/proton/files/lib/vkd3d:/proton/files/lib/wine"
        self.assertEqual(self.run_guest(probe, "--with-proton").stdout.strip(), expected)
        self.assertEqual(self.run_guest(probe).stdout.strip(), "unset")
        self.assertEqual(self.run_guest(probe, "--with-proton", "--env", "WINEDLLPATH=/game/dlls").stdout.strip(),
                         "/game/dlls")

    def test_an_unreadable_lan_block_stops_only_a_launch_with_network(self):
        self.save_prefs(None, "lan_block=203.0.113.7 router.example\n")
        result = self.cli("--headless", "--net", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lan_block: not an address or network: router.example", result.stderr)
        self.save_prefs(None, "lan_block=fe80::1%eth0\n")
        result = self.cli("--headless", "--net", self.game, "/bin/true", check=False)
        self.assertIn("lan_block: not an address or network: fe80::1%eth0", result.stderr)
        self.cli("--headless", self.game, "/bin/true")

    def test_lan_allowances_need_the_internet(self):
        for option in (["--lan"], ["--allow-lan", "10.0.50.105"]):
            result = self.cli("--headless", *option, self.game, "/bin/true", check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("need it", result.stderr)

    def test_check_reports_every_protection(self):
        result = self.cli("--check", check=False)
        lines = result.stdout.splitlines()
        marks = {line.split()[1]: line.split()[0] for line in lines}
        # pasta's SELinux domain is reported only where SELinux is on.
        selinux = ["pasta-domain"] if os.access("/sys/fs/selinux/context", os.W_OK) else []
        self.assertEqual(list(marks), ["flock", "sandbox", "seccomp", "landlock", "limits", "sound",
                                       "pipewire", "gpu", "venus", "gvisor", "microvm", "gamescope", "wayland",
                                       "satellite", "network", *selinux, "ntsync", "32-bit"], result.stdout)
        self.assertTrue(set(marks.values()) <= {"ok", "--", "!!"}, result.stdout)
        # Exit status 1 exactly when something a sandbox should have is missing:
        # here at least the playback-only server, the test runtime dir having none.
        self.assertEqual(marks["sound"], "!!")
        self.assertEqual(result.returncode, 1)
        filtered = load_seccomp().socketcall_closable() or os.uname().machine != "x86_64"
        self.assertEqual(marks["seccomp"], "ok" if filtered else "--")

    def test_a_stopped_sound_server_means_silence(self):
        # Set up, it is there to keep games off the desktop's own sockets:
        # one that crashed must not hand those back.
        def sound(args):
            return [a for a in args if "pulse" in a.lower() or "pipewire" in a.lower()]
        self.assertTrue(sound(self.recorded_args()))
        service = self.home / ".config/systemd/user/sandbox-pulse.service"
        service.parent.mkdir(parents=True)
        service.write_text("")
        self.assertEqual(sound(self.recorded_args()), [])
        result = self.cli("--headless", self.game, "/bin/true")
        self.assertIn("no playback-only sound server, so no sound", result.stderr)
        self.assertIn("systemctl --user restart sandbox-pulse", result.stderr)
        # No sound is no recording either.
        self.cli("--headless", "--require=audio", self.game, "/bin/true")
        self.assertRegex(self.cli("--check", check=False).stdout, r"!!\s+sound\s+the playback-only server is not running")
        # Nor with an XDG_CONFIG_HOME it was not set up with.
        self.env["XDG_CONFIG_HOME"] = str(self.base / "elsewhere")
        self.assertEqual(sound(self.recorded_args()), [])
        # One that died can leave its socket: set up as well, and not running.
        service.unlink()
        (self.runtime / "sandbox-pulse").mkdir()
        with socket.socket(socket.AF_UNIX) as dead:
            dead.bind(str(self.runtime / "sandbox-pulse" / "native"))
        self.assertEqual(sound(self.recorded_args()), [])
        self.assertIn("no playback-only sound server, so no sound",
                      self.cli("--headless", self.game, "/bin/true").stderr)
        self.assertRegex(self.cli("--check", check=False).stdout, r"(?m)^\s+!!\s+sound\s+the playback-only server is not running")

    def test_a_uid_of_its_own_gets_no_link_to_the_desktops_sound(self):
        # Kept from the game, but the folder of links is the sandbox's.
        with socket.socket(socket.AF_UNIX) as pipewire:
            pipewire.bind(str(self.runtime / "pipewire-0"))
            source = repo_path("sandbox-game").read_text()
            start = source.index('SANDBOX_PULSE="$RT/sandbox-pulse/native"')
            code = source[start:source.index("\n# ---- Discord ---", start)]
            for uid, linked in (("0", True), ("1", False), ("systemd", False)):
                out = subprocess.run(["bash", "-c", "set -eu; RT=$1; SEPARATE_UID=$2; MICROVM=0; GVISOR=0; NAME=x; PULSE_UNIT=/none\n"
                                      'required() { false; }; pulse_answers() { false; }\n'
                                      'runtime_socket() { echo "linked $1"; SOCKET_BIND=$1; }\n' + code,
                                      "test", str(self.runtime), uid], capture_output=True, text=True, check=True).stdout
                with self.subTest(uid=uid):
                    self.assertEqual("linked" in out, linked)

    def test_check_reports_the_pipewire_version_for_restricted_audio(self):
        (self.runtime / "sandbox-pulse").mkdir()
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(self.runtime / "sandbox-pulse" / "native"))
        listener.listen()
        self.addCleanup(listener.close)
        service = self.home / ".config/systemd/user/sandbox-pulse.service"
        service.parent.mkdir(parents=True)
        service.write_text("")
        scripts = self.base / "check-pipewire"
        scripts.mkdir()
        for name in ("sandbox-game", "sandbox-game-lib", "sandbox-landlock"):
            shutil.copy2(repo_path(name), scripts / name)
        library = scripts / "sandbox-game-lib"
        library.write_text(library.read_text() + '\npipewire_version() { printf "1.6.5\\n"; }\n')

        def line():
            result = subprocess.run([str(scripts / "sandbox-game"), "--check"], env=self.env,
                                    capture_output=True, text=True, timeout=20)
            return result, next(row for row in result.stdout.splitlines()
                                if row.split()[1] == "pipewire")

        result, old = line()
        self.assertEqual(old.split()[0], "!!", old)
        self.assertIn("1.6.5", old)
        self.assertIn("older than 1.6.6", old)
        self.assertIn("CVE-2026-5674", old)
        # A launch that requires playback-only sound does not start on it.
        launch = subprocess.run([str(scripts / "sandbox-game"), "--require", "audio",
                                 "--headless", str(self.game), "/bin/true"], env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertNotEqual(launch.returncode, 0)
        self.assertIn("PipeWire 1.6.5 is older than 1.6.6", launch.stderr)
        # Nor on one that was down as the requirements were checked.
        native = self.runtime / "sandbox-pulse" / "native"
        script = scripts / "sandbox-game"
        original = script.read_text()
        at = '\nSANDBOX_PULSE="$RT/sandbox-pulse/native"\n'
        self.assertEqual(original.count(at), 1)
        script.write_text(original.replace(at, f"\nmv {native}.later {native}{at}"))
        native.rename(f"{native}.later")
        launch = subprocess.run([str(script), "--require", "audio", "--headless", str(self.game), "/bin/true"],
                                env=self.env, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(launch.returncode, 0)
        self.assertIn("not starting game: PipeWire 1.6.5 is older than 1.6.6", launch.stderr)
        script.write_text(original)
        # The version counts for a server found running without its unit too.
        service.unlink()
        result, unitless = line()
        self.assertEqual(unitless.split()[0], "!!", unitless)
        service.write_text("")
        library.write_text(library.read_text().replace('printf "1.6.5\\n"',
                                                       'printf "1.6.6\\n"'))
        result, current = line()
        self.assertEqual(current.split()[0], "ok", current)
        self.assertIn("1.6.6", current)
        self.assertNotIn("older", current)
        library.write_text(library.read_text().replace('printf "1.6.6\\n"',
                                                       'printf "\\n"'))
        result, unknown = line()
        self.assertEqual(unknown.split()[0], "!!", unknown)
        self.assertIn("unknown", unknown)

    def test_check_names_what_32_bit_wine_cannot_find(self):
        # Proton runs on the system's libraries: a 32-bit Wine driver that
        # links one the system has no 32-bit copy of is named, while Wine's
        # own modules beside the driver are not. Each library comes with the
        # Protons that want it, once each, however many times one is found.
        gcc = shutil.which("gcc")
        if not gcc or not os.path.exists("/usr/lib/ld-linux.so.2"):
            self.skipTest("needs gcc and a 32-bit glibc")
        tools = self.home / ".local/share/Steam/compatibilitytools.d"
        proton, other = tools / "Proton Test", tools / "Other-Proton"
        drivers = proton / "files" / "lib" / "wine" / "i386-unix"
        stubs = self.base / "stubs"
        for folder in (drivers, stubs):
            folder.mkdir(parents=True)
        (proton / "proton").write_text("#!/bin/sh\n")
        (proton / "proton").chmod(0o755)
        source = self.base / "empty.c"
        source.write_text("int sandbox_test;\n")

        def build(path, *links):
            built = subprocess.run([gcc, "-m32", "-shared", "-nostdlib", f"-Wl,-soname,{path.name}",
                                    "-o", str(path), str(source), *links], capture_output=True, text=True)
            if built.returncode:
                self.skipTest("cannot build 32-bit libraries: " + built.stderr)

        build(drivers / "ntdll.so")
        build(stubs / "libsandbox-gone.so.1")
        build(drivers / "winex11.so", "-L", str(drivers), "-l:ntdll.so",
              "-L", str(stubs), "-l:libsandbox-gone.so.1")
        shutil.copytree(proton, other)
        build(other / "files/lib/wine/i386-unix/winepulse.so", "-L", str(stubs), "-l:libsandbox-gone.so.1")
        shutil.rmtree(stubs)
        self.env["PROTON_DIR"] = str(proton)

        def line():
            result = self.cli("--check", check=False)
            return next(l for l in result.stdout.splitlines() if l.split()[1] == "32-bit")

        found = line()
        self.assertEqual(found.split()[0], "!!", found)
        self.assertIn("lack libsandbox-gone.so.1 (Proton Test, Other-Proton): install", found)
        self.assertNotIn("ntdll.so", found)
        build(drivers / "winex11.so", "-L", str(drivers), "-l:ntdll.so")
        self.assertIn("lack libsandbox-gone.so.1 (Other-Proton): install", line())
        shutil.rmtree(other)
        self.assertNotIn("libsandbox-gone.so.1", line())
        # A WoW64 build has no 32-bit drivers, and needs no 32-bit libraries.
        shutil.rmtree(proton / "files")
        self.assertEqual(line().split()[0], "--")

    def test_proton_under_gamescope_uses_its_xwayland(self):
        # Wine's Wayland driver needs protocols gamescope's server lacks, and
        # Proton's Wayland setting leaves Wine nothing else: under gamescope,
        # Proton is kept to gamescope's Xwayland even with --wayland.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        args = self.recorded_args("--gamescope", "--wayland", "--proton=" + str(proton))
        self.assertIn("gamescope", args)
        self.assertNotIn("STEAM_COMPAT_CONFIG", args)
        self.assertNotIn("--expose-wayland", args)
        # Not Proton: --wayland under gamescope still gets gamescope's socket.
        self.assertIn("--expose-wayland", self.recorded_args("--gamescope", "--wayland"))

    def test_split_display_keeps_native_wayland_and_private_x11_available(self):
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        args = self.recorded_args("--wayland-x11", "--proton=" + str(proton),
                                  "--x11-exe=Vendor Launcher.exe")
        self.assertIn("gamescope", args)
        self.assertLess(args.index("--gamescope-on-demand"), args.index("gamescope"))
        self.assertNotIn("--gamescope-on-demand", self.recorded_args("--gamescope", "--proton=" + str(proton)))
        self.assertIn("WINE_GRAPHICS_DRIVER", args)
        self.assertEqual(args[args.index("WINE_GRAPHICS_DRIVER") + 1], "wayland")
        self.assertEqual(args[args.index("PROTON_USE_X11_EXCLUSIVE") + 1], "Vendor Launcher.exe")
        self.assertNotIn("--expose-wayland", args)
        self.assertNotIn("STEAM_COMPAT_CONFIG", args)
        self.assertNotIn("/tmp/.Xauthority", args)
        self.assertNotIn(":123", args)  # recorded_args deliberately supplies a host DISPLAY
        inner = args.index("--unix-connect-where-writable")
        rules = args[args.index("/run/sandbox-landlock", args.index("gamescope")):inner]
        self.assertEqual(rules[rules.index("--unix-connect") + 1], "/run/host-wayland/wayland-0")
        self.assertFalse([r for k, r in enumerate(rules[1:]) if rules[k] == "--rw"
                          and r.startswith("/run/host-wayland")])
        # Set for the game's starter, which is also what sandbox-attach asks
        # to start a program: that one can then find the socket it may use.
        starter = args.index("/run/sandbox-landlock", args.index("gamescope"))
        self.assertEqual(args[starter - 2:starter], ["env", "WAYLAND_DISPLAY=/run/host-wayland/wayland-0"])
        self.assertNotIn("WAYLAND_DISPLAY=/run/host-wayland/wayland-0", args[inner:])
        # Gamescope's WSI layer hooks nothing beside the desktop's socket, and
        # would only ask about every swapchain: it stays out of the game, and
        # out of what sandbox-attach starts, which gets the environment gamescope
        # gave the starter, not what is set after it.
        self.assertEqual(args[args.index("DISABLE_GAMESCOPE_WSI") + 1], "1")
        self.assertLess(args.index("DISABLE_GAMESCOPE_WSI"), args.index("gamescope"))
        self.assertNotIn("DISABLE_GAMESCOPE_WSI", self.recorded_args("--gamescope", "--proton=" + str(proton)))
        # Split display is its own: an added --wayland asks nothing of gamescope.
        both = self.recorded_args("--wayland", "--wayland-x11", "--proton=" + str(proton))
        self.assertNotIn("--expose-wayland", both)
        self.assertNotIn("STEAM_COMPAT_CONFIG", both)
        self.assertIn("WINE_GRAPHICS_DRIVER", both)

    def test_appimages_unpack_instead_of_mounting(self):
        # No FUSE in the sandbox: an AppImage's runtime is told to unpack itself.
        for display in ([], ["--headless"], ["--wayland"]):
            with self.subTest(display=display):
                self.assertEqual(self.env_values(self.recorded_args(*display), "APPIMAGE_EXTRACT_AND_RUN"), ["1"])
        # A game's own --env still wins.
        args = self.recorded_args("--env=APPIMAGE_EXTRACT_AND_RUN=0")
        self.assertEqual(self.env_values(args, "APPIMAGE_EXTRACT_AND_RUN"), ["1", "0"])

    def test_hdr_reaches_dxvk_and_gamescope(self):
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)

        setenv = self.env_values

        def gamescope(args):
            gs = args.index("gamescope")
            return args[gs + 1:args.index("--", gs)]

        args = self.recorded_args("--hdr", "--proton=" + str(proton))
        self.assertEqual(setenv(args, "DXVK_HDR"), ["1"])
        self.assertEqual(gamescope(args).count("--hdr-enabled"), 1)
        # Asked for by hand as well: once is enough.
        args = self.recorded_args("--hdr", "--gamescope=--hdr-enabled -W 1920 -H 1080")
        self.assertEqual(gamescope(args).count("--hdr-enabled"), 1)
        # Native Wayland: the desktop's compositor, no gamescope to tell.
        args = self.recorded_args("--hdr", "--wayland", "--proton=" + str(proton))
        self.assertEqual(setenv(args, "DXVK_HDR"), ["1"])
        self.assertNotIn("gamescope", args)
        # Split display: the game is on the desktop, gamescope only shows launchers.
        args = self.recorded_args("--hdr", "--wayland-x11", "--proton=" + str(proton))
        self.assertEqual(setenv(args, "DXVK_HDR"), ["1"])
        self.assertNotIn("--hdr-enabled", gamescope(args))
        # A game's own --env still wins.
        args = self.recorded_args("--hdr", "--env=DXVK_HDR=0", "--proton=" + str(proton))
        self.assertEqual(setenv(args, "DXVK_HDR"), ["1", "0"])
        # Off unless asked.
        args = self.recorded_args("--proton=" + str(proton))
        self.assertEqual(setenv(args, "DXVK_HDR"), [])
        self.assertNotIn("--hdr-enabled", args)
        # X11 has none: said, and left out.
        self.assertEqual(setenv(self.recorded_args("--hdr", "--host-x11"), "DXVK_HDR"), [])
        self.assertIn("X11 has no HDR", self.cli("--hdr", "--host-x11", self.game, "/bin/true").stderr)

    def test_gamescope_frames_spares_menu_bars_only_under_gamescope(self):
        # Under gamescope Proton's Wine drops every window's frame, menu bar
        # included, except for a few SteamGameIds; the option names one of them.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        use = "--proton=" + str(proton)

        def game_ids(*options):
            args = self.recorded_args(use, *options)
            return self.env_values(args, "SteamGameId")

        self.assertEqual(game_ids("--gamescope-frames"), ["613830"])
        self.assertEqual(game_ids("--gamescope-frames", "--gamescope=-f -W 1920 -H 1080"), ["613830"])
        # Split display: the launchers' X11 windows are in gamescope.
        self.assertEqual(game_ids("--gamescope-frames", "--wayland-x11"), ["613830"])
        self.assertEqual(game_ids(), [])
        # A game's own --env still wins.
        self.assertEqual(game_ids("--gamescope-frames", "--env=SteamGameId=1"), ["613830", "1"])
        # Nothing drops frames without gamescope: said, and left out.
        self.assertEqual(game_ids("--gamescope-frames", "--wayland"), [])
        self.assertIn("without gamescope",
                      self.cli(use, "--gamescope-frames", "--wayland", self.game, "/bin/true").stderr)
        for name in ("xwayland-satellite", "Xwayland"):
            executable = self.base / "bin" / name
            executable.write_text("#!/bin/sh\nexit 99\n")
            executable.chmod(0o755)
        self.assertEqual(game_ids("--gamescope-frames", "--wayland-x11", "--x11-backend=satellite"), [])
        # With steam.exe the ID would also say which Steam game this is.
        self.assertEqual(game_ids("--gamescope-frames", "--steam"), [])
        self.assertIn("does nothing with --steam",
                      self.cli(use, "--gamescope-frames", "--steam", self.game, "/bin/true").stderr)
        result = self.cli("--headless", "--gamescope-frames", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("needs --proton", result.stderr)

    def test_split_display_keeps_gamescope_windowed(self):
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        args = self.recorded_args("--wayland-x11", "--proton=" + str(proton),
                                  "--gamescope=-f -W 1920 -H 1080 --fullscreen")
        gs = args.index("gamescope")
        self.assertEqual(args[gs + 1:args.index("--", gs)], ["-W", "1920", "-H", "1080"])
        # Not split: fullscreen as asked.
        args = self.recorded_args("--proton=" + str(proton), "--gamescope=-f -W 1920 -H 1080")
        self.assertIn("-f", args[args.index("gamescope"):])

    def fake_compositor(self, outputs, contexts=None, refuse=False):
        """Serve wl_output and xdg-output for OUTPUTS on the test's Wayland socket.

        Each output is (mode width, mode height, transform, logical x, y, w, h).
        With CONTEXTS, a list, it also offers security-context-v1 and appends
        each context made: its metadata and the descriptors it was given.
        REFUSE answers the commit with a protocol error instead.
        """
        import socket, threading
        path = self.runtime / "wayland-0"
        server = socket.socket(socket.AF_UNIX)
        server.bind(str(path))
        server.listen()
        self.addCleanup(server.close)

        def event(obj, opcode, payload=b""):
            return struct.pack("=II", obj, (8 + len(payload)) << 16 | opcode) + payload

        def string(text):
            raw = text.encode() + b"\0"
            return struct.pack("=I", len(raw)) + raw + b"\0" * (-len(raw) % 4)

        def take_string(body):
            return body[4:4 + struct.unpack_from("=I", body)[0] - 1].decode()

        def serve(conn):
            data, registry, bound, fds, made = b"", None, {}, [], {}
            with conn:
                while True:
                    while len(data) < 8 or len(data) < struct.unpack_from("=II", data)[1] >> 16:
                        chunk, received, _, _ = socket.recv_fds(conn, 65536, 4)
                        fds += received
                        if not chunk:
                            return
                        data += chunk
                    obj, word = struct.unpack_from("=II", data)
                    body, data = data[8:word >> 16], data[word >> 16:]
                    opcode, out = word & 0xffff, b""
                    if obj == 1 and opcode == 1:                 # get_registry
                        registry = struct.unpack_from("=I", body)[0]
                        for i in range(len(outputs)):
                            out += event(registry, 0, struct.pack("=I", i + 1) + string("wl_output")
                                         + struct.pack("=I", 4))
                        out += event(registry, 0, struct.pack("=I", 100)
                                     + string("zxdg_output_manager_v1") + struct.pack("=I", 3))
                        if contexts is not None:
                            out += event(registry, 0, struct.pack("=I", 200)
                                         + string("wp_security_context_manager_v1") + struct.pack("=I", 1))
                    elif obj == 1 and opcode == 0:               # sync
                        out = event(struct.unpack_from("=I", body)[0], 0, struct.pack("=I", 0))
                    elif obj == registry:                        # bind
                        name = struct.unpack_from("=I", body)[0]
                        size = struct.unpack_from("=I", body, 4)[0]
                        new = struct.unpack_from("=I", body, 8 + (size + 3) // 4 * 4 + 4)[0]
                        bound[new] = name
                        if name <= len(outputs):
                            w, h, transform = outputs[name - 1][:3]
                            out = event(new, 0, struct.pack("=5i", 0, 0, 600, 340, 0) + string("Make")
                                        + string("Model") + struct.pack("=i", transform))
                            out += event(new, 1, struct.pack("=Iiii", 3, w, h, 60000))
                            out += event(new, 2)
                    elif bound.get(obj) == 100 and opcode == 1:  # get_xdg_output
                        new, output = struct.unpack_from("=II", body)
                        lx, ly, lw, lh = outputs[bound[output] - 1][3:]
                        out = event(new, 0, struct.pack("=ii", lx, ly)) + event(new, 1, struct.pack("=ii", lw, lh))
                    elif bound.get(obj) == 200 and opcode == 1:  # create_listener
                        listen_fd, close_fd = fds[:2]
                        del fds[:2]
                        made[struct.unpack_from("=I", body)[0]] = {
                            "listen": listen_fd, "close": close_fd, "committed": False}
                    elif obj in made and opcode in (1, 2, 3):    # engine, app ID, instance
                        made[obj][("engine", "app_id", "instance")[opcode - 1]] = take_string(body)
                    elif obj in made and opcode == 4:            # commit
                        if refuse:
                            out = event(1, 0, struct.pack("=II", obj, 2) + string("refused"))
                            conn.sendall(out)
                            return
                        made[obj]["committed"] = True
                        contexts.append(made[obj])
                    conn.sendall(out)

        def accept():
            while True:
                try:
                    conn, _ = server.accept()
                except OSError:
                    return
                threading.Thread(target=serve, args=(conn,), daemon=True).start()
        threading.Thread(target=accept, daemon=True).start()

    def test_security_context_gives_the_sandbox_a_socket_of_its_own(self):
        # Where the compositor offers security-context-v1 (KWin), the sandbox
        # gets a listener the compositor marks as sandboxed instead of the
        # desktop's socket, named after the manager's shortcuts; the listener
        # ends, and its folder goes, with the launch.
        contexts = []
        self.fake_compositor([(1920, 1080, 0, 0, 0, 1920, 1080)], contexts)
        host = str(self.runtime / "wayland-0")
        name = "Some-Game"
        for options, inside in ((("--wayland",), str(self.runtime / "wayland-0")),
                                ((), "/run/host-wayland/wayland-0")):
            args = self.recorded_args("--name", name, *options)
            self.assertNotIn("/run/sandbox-display", args)
            binds = [args[i + 1] for i in range(len(args) - 2)
                     if args[i] == "--ro-bind" and args[i + 2] == inside]
            self.assertEqual(len(binds), 1)
            self.assertNotEqual(binds[0], host)
            own = Path(binds[0])
            self.assertEqual(own.parent.parent, self.runtime)
            self.assertTrue(own.parent.name.startswith("sandbox-game-wayland."))
            self.assertFalse(own.parent.exists(), "the socket's folder outlived the launch")
            context = contexts.pop()
            self.assertEqual(contexts, [])
            self.assertEqual(context["engine"], "eu.nosini.SandboxGame")
            self.assertEqual(context["app_id"], "sandbox-game-" + name)
            self.assertTrue(context["instance"].startswith(name + "."))
            # Bound to the path the sandbox got, listening, and over: the
            # compositor's end of what the launcher held reads end-of-file.
            import socket
            with socket.socket(fileno=os.dup(context["listen"])) as listener:
                self.assertEqual(listener.getsockname(), str(own))
                self.assertEqual(listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN), 1)
            self.assertEqual(os.read(context["close"], 1), b"")
            os.close(context["listen"])
            os.close(context["close"])

    def test_refused_security_context_falls_back_with_a_warning(self):
        self.fake_compositor([(1920, 1080, 0, 0, 0, 1920, 1080)], [], refuse=True)
        host = str(self.runtime / "wayland-0")
        args = self.recorded_args("--wayland")
        source = next(args[i + 1] for i in range(len(args) - 2)
                      if args[i] == "--ro-bind" and args[i + 2] == host)
        self.assertNotEqual(source, host)
        self.assertEqual(Path(source).name, "wayland-0")
        self.assertEqual(Path(source).parent.parent.name, "sandbox-game-sockets")
        self.assertFalse(Path(source).parent.exists(), "the socket's folder outlived the launch")
        result = self.cli("--wayland", self.game, "/bin/true")
        self.assertIn("offers a security context but did not make one", result.stderr)
        self.assertEqual(list(self.runtime.glob("sandbox-game-wayland.*")), [])

    def test_check_reports_the_security_context(self):
        self.env["WAYLAND_DISPLAY"] = "wayland-0"
        self.fake_compositor([(1920, 1080, 0, 0, 0, 1920, 1080)], [])
        result = self.cli("--check", check=False)
        self.assertRegex(result.stdout, r"ok  wayland +the desktop gives each sandbox a socket")

    def test_split_display_x11_screen_covers_wines_desktop(self):
        # Wine's Wayland driver sets the monitors out at their own pixel sizes;
        # X11 windows placed on that desktop must lie on gamescope's X screen
        # too, or clicks land away from where the pointer is drawn.
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        def nested(*options):
            args = self.recorded_args("--wayland-x11", "--proton=" + str(proton), *options)
            gs = args[args.index("gamescope") + 1:]
            return gs[:gs.index("--")]
        # Two 4K monitors at 150%, side by side: 2560 logical pixels apart, but
        # 3840 real ones each.
        self.fake_compositor([(3840, 2160, 0, 2560, 0, 2560, 1440),
                              (3840, 2160, 0, 0, 0, 2560, 1440)])
        self.assertEqual(nested(), ["-w", "7680", "-h", "2160"])
        self.assertEqual(nested("--gamescope=-W 1920 -H 1080"), ["-W", "1920", "-H", "1080", "-w", "7680", "-h", "2160"])
        # A size set by hand is left alone.
        self.assertEqual(nested("--gamescope=-w 2560 -h 1440"), ["-w", "2560", "-h", "1440"])
        # Not split display: gamescope's screen is the game's, as before.
        args = self.recorded_args("--gamescope", "--proton=" + str(proton))
        self.assertNotIn("-w", args[args.index("gamescope"):])

    def test_split_display_x11_screen_turns_with_its_monitor(self):
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        # A 1920x1080 panel turned upright beside a 2560x1440 one, both at 100%.
        self.fake_compositor([(2560, 1440, 0, 0, 0, 2560, 1440),
                              (1920, 1080, 1, 2560, 0, 1080, 1920)])
        args = self.recorded_args("--wayland-x11", "--proton=" + str(proton))
        gs = args.index("gamescope")
        self.assertEqual(args[gs + 1:gs + 5], ["-w", "3640", "-h", "1920"])

    def test_split_display_without_monitor_layout_still_starts(self):
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        # recorded_args' socket accepts no connections: no layout, no -w.
        args = self.recorded_args("--wayland-x11", "--proton=" + str(proton))
        self.assertEqual(args[args.index("gamescope") + 1], "--")

    def test_split_executable_option_needs_a_value(self):
        for options in (["--x11-exe", "--net"], ["--x11-exe", ""]):
            with self.subTest(options=options):
                result = self.cli("--proton", "--wayland-x11", *options, self.game, "play.exe", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--x11-exe needs an executable name", result.stderr)

    def test_split_display_gamescope_comes_and_goes_beside_the_game(self):
        # Closing gamescope's window ends the X11 programs in it, not the game
        # beside it; the next X11 program opens it again, on the same DISPLAY.
        import socket
        import threading
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.runtime / "wayland-split"))
        listener.listen()
        listener.settimeout(8)
        def serve():
            # The first two connections ask for the monitor layout and a
            # security context before the sandbox starts, and get no answer
            # they can use; the third is the game's.
            for _ in range(3):
                connection, _ = listener.accept()
                with connection:
                    connection.sendall(b"wayland")
        self.env["WAYLAND_DISPLAY"] = "wayland-split"
        self.env["DISPLAY"] = ":123"
        # Gamescope as far as the sandbox sees it: an Xwayland display of its
        # choosing, with a lock file naming it and an abstract socket, and its
        # X11 programs gone when its window is closed. Real bwrap mounts and
        # both Landlock domains around it.
        gamescope = self.game / "gamescope"
        gamescope.write_text('''#!/usr/bin/python3
import array, os, signal, socket
log = open(os.path.expanduser("~/gamescope.log"), "a", buffering=1)
def terminated(*_):
    log.write("terminated\\n")
    os._exit(0)
signal.signal(signal.SIGTERM, terminated)
log.write(f"started {'DISPLAY' in os.environ} {os.environ.get('WAYLAND_DISPLAY')}\\n")
n = 1
while os.path.exists(f"/tmp/.X{n}-lock"):
    n += 1
with open(f"/tmp/.X{n}-lock", "w") as lock:
    lock.write("%10d\\0" % os.getpid())   # as wlroots writes it
server = socket.socket(socket.AF_UNIX)
server.bind(f"\\0/tmp/.X11-unix/X{n}")
server.listen()
clients = []
while True:
    client, _ = server.accept()
    clients.append(client)
    data, anc, _, _ = client.recvmsg(64, socket.CMSG_SPACE(4))
    if data in (b"close", b"crash"):
        os.unlink(f"/tmp/.X{n}-lock")
        # Before the clients: at a process's end the newest descriptors close
        # first, and a program back in between would still connect here.
        server.close()
        os._exit(0 if data == b"close" else 2)
    fds = array.array("i")
    for _, _, raw in anc:
        fds.frombytes(raw)
    client.sendall(data + b" " + (os.read(fds[0], 64) if fds else b""))
''')
        gamescope.chmod(0o755)
        # Gamescope starts from the system's PATH, whatever --env says: have
        # bwrap start this one by its path instead.
        bindir = self.base / "bin"
        bindir.mkdir()
        (bindir / "gamescope").symlink_to(gamescope)
        bwrap = bindir / "bwrap"
        bwrap.write_text('''#!/bin/bash
args=()
for arg; do
    [ "$arg" != gamescope ] || arg=/game/gamescope
    args+=( "$arg" )
done
exec /usr/bin/bwrap "${args[@]}"
''')
        bwrap.chmod(0o755)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (proton / "proton").chmod(0o755)
        probe = '''
import array, os, socket, sys
assert os.environ["WINE_GRAPHICS_DRIVER"] == "wayland"
assert os.environ["DISPLAY"] == ":0"
assert "STEAM_COMPAT_CONFIG" not in os.environ
assert not os.path.exists("/tmp/.X11-unix/X123")
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(3)
    client.connect(os.environ["WAYLAND_DISPLAY"])
    print(client.recv(64).decode())
def x11(message, fd=None):
    client = socket.socket(socket.AF_UNIX)
    client.settimeout(5)
    client.connect("/tmp/.X11-unix/X0")
    client.sendmsg([message], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [fd]))] if fd else [])
    return client
r, w = os.pipe()
os.write(w, b"descriptor")
launcher = x11(b"launcher", r)
print(launcher.recv(64).decode())
print(x11(sys.argv[1].encode()).recv(64) == launcher.recv(64) == b"")
if sys.argv[3] == "reopen":
    print(x11(b"again").recv(64).decode().strip())
sys.exit(int(sys.argv[2]))
'''
        def split(name, end, code, reopen=True):
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            result = self.cli("--wayland-x11", "--proton=" + str(proton), "--name", name,
                              self.game, "/usr/bin/python3", "-c", probe,
                              end, code, "reopen" if reopen else "", check=False)
            self.assertEqual(result.stdout.splitlines(),
                             ["wayland", "launcher descriptor", "True"] + ["again"] * reopen, result.stderr)
            thread.join(timeout=1)
            self.assertFalse(thread.is_alive())
            log = (self.home / "game-sandboxes" / name / "home" / "gamescope.log").read_text()
            started = "started False /run/host-wayland/wayland-0"
            self.assertEqual(log.splitlines(), [started] + [started, "terminated"] * reopen)
            return result
        result = split("split", "close", "3")
        self.assertEqual(result.returncode, 3, result.stderr)
        # A launcher that Xlib ends with status 1 as its window closes has not
        # failed; one that ends so as gamescope crashes, or with a window open
        # again, still has.
        result = split("split-closed", "close", "1", reopen=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = split("split-reopened", "close", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        result = split("split-crashed", "crash", "1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("gamescope ended with status 2", result.stderr)

    def test_programs_attached_to_split_display_find_the_desktop_socket(self):
        # The game's Wayland connection is what a program attached to check on
        # the game (vulkaninfo, say) needs to see as well.
        import socket
        import threading
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.runtime / "wayland-attach"))
        listener.listen()
        listener.settimeout(8)
        def serve():
            # The monitor layout and security context queries before the
            # sandbox starts, then the attached program's.
            for _ in range(3):
                connection, _ = listener.accept()
                with connection:
                    connection.sendall(b"wayland")
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        self.env["WAYLAND_DISPLAY"] = "wayland-attach"
        self.env["DISPLAY"] = ":123"
        # Never started: nothing here connects to X11.
        gamescope = self.game / "gamescope"
        gamescope.write_text("#!/bin/sh\nexit 99\n")
        gamescope.chmod(0o755)
        self.env["PATH"] = str(self.game) + ":/usr/bin:/bin"
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text('#!/bin/sh\nshift\nexec "$@"\n')
        (proton / "proton").chmod(0o755)
        name = "split-attach-" + self.base.name
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--wayland-x11", "--proton=" + str(proton), "--name", name,
             str(self.game), "/bin/sh", "-c", "echo ready; exec sleep 30"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.communicate(timeout=10)
        self.addCleanup(stop)
        self.assertEqual(proc.stdout.readline().strip(), "ready", proc.stderr.read()
                         if proc.poll() is not None else "")
        result = self.attach(name, "--exec", "--", "/usr/bin/python3", "-c",
                             "import os, socket\n"
                             "s = socket.socket(socket.AF_UNIX)\n"
                             "s.settimeout(3)\n"
                             "s.connect(os.environ['WAYLAND_DISPLAY'])\n"
                             "print(os.environ['WAYLAND_DISPLAY'], s.recv(64).decode())\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "/run/host-wayland/wayland-0 wayland")
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())

    def test_split_mangohud_keeps_config_but_disables_x11_shortcut_polling(self):
        self.recorded_args()  # command recorders and the validated Wayland socket
        wrapper = self.base / "bin" / "mangohud"
        wrapper.write_text('#!/bin/sh\nexec "$@"\n')
        wrapper.chmod(0o755)
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text('#!/bin/sh\nexit 0\n')
        (proton / "proton").chmod(0o755)
        config = self.home / ".config" / "MangoHud"
        config.mkdir(parents=True)
        (config / "MangoHud.conf").write_text('fps_limit=60\ntoggle_hud=F12\n')

        def settings(*options):
            args = self.recorded_args("--proton=" + str(proton), *options)
            if "--mangohud" in options:
                self.assertIn("mangohud", args)
                self.assertIn(str(config), args)
            vals = self.env_values(args, "MANGOHUD_CONFIG")
            return vals[-1] if vals else None

        bindings = {"toggle_hud", "toggle_hud_position", "toggle_preset", "reset_fps_metrics",
                    "toggle_fps_limit", "toggle_logging", "reload_cfg", "upload_log", "upload_logs"}
        default = settings("--wayland-x11", "--mangohud")
        values = dict(option.split("=", 1) if "=" in option else (option, "1")
                      for option in default.split(","))
        self.assertEqual(values.pop("read_cfg"), "1")
        self.assertEqual(values, dict.fromkeys(bindings, ""))
        custom = settings("--wayland-x11", "--mangohud",
                          "--env=MANGOHUD_CONFIG=read_cfg,fps_limit=40,toggle_hud=F12,permit_upload=1")
        values = dict(option.split("=", 1) if "=" in option else (option, "1")
                      for option in custom.split(","))
        self.assertEqual(values.pop("read_cfg"), "1")
        self.assertEqual(values.pop("fps_limit"), "40")
        self.assertEqual(values.pop("permit_upload"), "1")
        self.assertEqual(values, dict.fromkeys(bindings, ""))
        empty = settings("--wayland-x11", "--mangohud", "--env=MANGOHUD_CONFIG=")
        self.assertFalse(empty.startswith(","))
        self.assertIsNone(settings("--wayland-x11"))
        self.assertIsNone(settings("--wayland", "--mangohud"))

    def test_satellite_split_display_protects_its_internal_wayland_socket(self):
        self.recorded_args()
        for name in ("xwayland-satellite", "Xwayland"):
            executable = self.base / "bin" / name
            executable.write_text("#!/bin/sh\nexit 99\n")
            executable.chmod(0o755)
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        args = self.recorded_args("--wayland-x11", "--x11-backend=satellite",
                                  "--proton=" + str(proton))
        self.assertNotIn("gamescope", args)
        self.assertNotIn("--gamescope-on-demand", args)
        self.assertIn("--x11-server=30", args)
        self.assertIn("XDG_RUNTIME_DIR=/run/sandbox-x11", args)
        server = next(i for i in range(len(args) - 3)
                      if args[i + 1:i + 4] == [":0", "-nolisten", "tcp"])
        self.assertEqual(args[server], "/run/sandbox-x11-bin/xwayland-satellite")
        # Found on the host's PATH, outside the sandbox's own: mounted by
        # absolute path, with satellite looking up Xwayland beside itself.
        self.assertIn("PATH=/run/sandbox-x11-bin:/usr/bin:/bin", args)
        mounts = list(zip(args, args[1:], args[2:]))
        self.assertIn(("--ro-bind", str(self.base / "bin" / "xwayland-satellite"),
                       "/run/sandbox-x11-bin/xwayland-satellite"), mounts)
        self.assertIn(("--ro-bind", str(self.base / "bin" / "Xwayland"),
                       "/run/sandbox-x11-bin/Xwayland"), mounts)
        starts = [i for i, a in enumerate(args)
                  if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"]]
        outer, inner = [args[i + 1:args.index("--", i)] for i in starts]
        self.assertIn(("--rw", "/run/sandbox-x11"), list(zip(outer, outer[1:])))
        self.assertNotIn("/run/sandbox-x11", inner)
        self.assertIn(("--unix-connect", "/run/host-wayland/wayland-0"), list(zip(inner, inner[1:])))
        self.assertNotIn(":123", args)

        mangohud = self.base / "bin" / "mangohud"
        mangohud.write_text('#!/bin/sh\nexec "$@"\n')
        mangohud.chmod(0o755)
        args = self.recorded_args("--wayland-x11", "--x11-backend=satellite", "--mangohud", "--hdr",
                                  "--env=MANGOHUD_CONFIG=read_cfg,toggle_hud=F12",
                                  "--proton=" + str(proton))
        self.assertEqual(self.env_values(args, "MANGOHUD_CONFIG")[-1], "read_cfg,toggle_hud=F12")
        self.assertEqual(self.env_values(args, "DXVK_HDR")[-1], "1")
        self.assertNotIn("--hdr-enabled", args)

        # A locally built helper installed under ~/.local/lib/sandbox-game is
        # mounted read-only, ahead of the system package.
        helper = self.home / ".local/lib/sandbox-game/sandbox-xwayland-satellite"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.write_text("#!/bin/sh\nexit 99\n")
        helper.chmod(0o755)
        args = self.recorded_args("--wayland-x11", "--x11-backend=satellite", "--proton=" + str(proton))
        mounted = args.index(str(helper))
        self.assertEqual(args[mounted - 1:mounted + 2],
                         ["--ro-bind", str(helper), "/run/sandbox-x11-bin/xwayland-satellite"])
        server = args.index("--x11-server=30")
        self.assertIn("/run/sandbox-x11-bin/xwayland-satellite", args[server:])

        self.env["SANDBOX_X11_TIMEOUT"] = "90"
        args = self.recorded_args("--wayland-x11", "--x11-backend=satellite", "--proton=" + str(proton))
        self.assertIn("--x11-server=90", args)
        self.env["SANDBOX_X11_TIMEOUT"] = "soon"
        result = self.cli("--wayland-x11", "--x11-backend=satellite", "--proton=" + str(proton),
                          self.game, "play.exe", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SANDBOX_X11_TIMEOUT must be", result.stderr)

    def test_satellite_names_windows_after_the_sandbox_where_it_can(self):
        """A satellite with -app-id gives every window the menu entry's
        name; one without it (upstream's) gets no option it would reject."""
        self.recorded_args()                    # the bwrap recorder and the socket
        scripts = self.base / "satellite-scripts"
        scripts.mkdir()
        for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                     "sandbox-landlock", "sandbox-attach"):
            shutil.copy2(repo_path(name), scripts / name)
        xwayland = self.base / "bin" / "Xwayland"
        xwayland.write_text("#!/bin/sh\nexit 99\n")
        xwayland.chmod(0o755)
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        helper = scripts / "sandbox-xwayland-satellite"

        def server_args(help_lines):
            text = self.base / "satellite-help"
            text.write_text("use: xwayland-satellite [:<display>] [option]\n"
                            + "".join(line + "\n" for line in help_lines))
            helper.write_text(f"#!/bin/sh\n[ \"$1\" = -help ] || exit 99\nexec cat {text}\n")
            helper.chmod(0o755)
            result = subprocess.run(
                [str(scripts / "sandbox-game"), "--wayland-x11", "--x11-backend=satellite",
                 "--proton=" + str(proton), "--name", "Some-Game", self.game, "play.exe"],
                env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = json.loads(result.stdout)
            server = args.index("/run/sandbox-x11-bin/xwayland-satellite", args.index("--x11-server=30"))
            return args[server + 1:server + 6]

        self.assertEqual(server_args(["-ac                       disable access control",
                                      "-app-id id                give every window this app ID"]),
                         [":0", "-nolisten", "tcp", "-app-id", "sandbox-game-Some-Game"])
        self.assertNotIn("-app-id", server_args(["-ac                       disable access control"]))
        # Only an option of its own, not a word in another's help.
        self.assertNotIn("-app-id", server_args(["-foo                      unlike -app-id x"]))

    @unittest.skipUnless(os.environ.get("TEST_SATELLITE") == "1", "set TEST_SATELLITE=1 for real satellite/Weston")
    def test_live_satellite_windows_and_internal_socket_isolation(self):
        for program in ("weston", "xwayland-satellite", "Xwayland"):
            if not shutil.which(program):
                self.skipTest(f"{program} is not installed")
        self.env["WAYLAND_DISPLAY"] = "satellite-test"
        log = (self.base / "weston.log").open("w")
        self.addCleanup(log.close)
        weston = subprocess.Popen(
            ["weston", "--backend=headless", "--renderer=pixman", "--no-config",
             "--socket=satellite-test", "--idle-time=0"], env=self.env, stdout=log, stderr=log)
        def stop_weston():
            weston.terminate()
            weston.wait(timeout=5)
        self.addCleanup(stop_weston)
        deadline = time.monotonic() + 5
        while not (self.runtime / "satellite-test").exists():
            if weston.poll() is not None or time.monotonic() > deadline:
                self.fail("headless Weston did not start: " + (self.base / "weston.log").read_text())
            time.sleep(0.05)
        proton = self.base / "proton"
        proton.mkdir()
        runner = proton / "proton"
        runner.write_text("#!/bin/sh\nexec /usr/bin/python3 -I /game/probe.py\n")
        runner.chmod(0o755)
        (self.game / "probe.py").write_text('''
import ctypes, os, socket, time
from pathlib import Path
assert os.environ['DISPLAY'] == ':0'
assert os.environ['WAYLAND_DISPLAY'] == '/run/host-wayland/wayland-0'
with socket.socket(socket.AF_UNIX) as wayland:
    wayland.connect(os.environ['WAYLAND_DISPLAY'])
internal = [p for p in Path('/run/sandbox-x11').iterdir() if p.is_socket()]
assert internal
for path in internal:
    try:
        with socket.socket(socket.AF_UNIX) as bypass:
            bypass.connect(str(path))
    except PermissionError:
        pass
    else:
        raise AssertionError('satellite internal Wayland socket is accessible')
x = ctypes.CDLL('libX11.so.6')
x.XOpenDisplay.restype = ctypes.c_void_p
x.XOpenDisplay.argtypes = [ctypes.c_char_p]
d = x.XOpenDisplay(None)
assert d
x.XDefaultRootWindow.restype = ctypes.c_ulong
x.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
root = x.XDefaultRootWindow(d)
x.XCreateSimpleWindow.restype = ctypes.c_ulong
x.XCreateSimpleWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_ulong, ctypes.c_ulong]
for name in ('XMapWindow', 'XDestroyWindow'):
    getattr(x, name).argtypes = [ctypes.c_void_p, ctypes.c_ulong]
x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
x.XCloseDisplay.argtypes = [ctypes.c_void_p]
windows = [x.XCreateSimpleWindow(d, root, 0, 0, 320, 240, 0, 0, 0) for _ in range(2)]
for w in windows:
    x.XMapWindow(d, w)
x.XSync(d, 0)
time.sleep(0.1)
for w in windows:
    x.XDestroyWindow(d, w)
    x.XSync(d, 0)
    time.sleep(0.1)
x.XCloseDisplay(d)
print('X11 windows closed independently; desktop Wayland works; satellite socket denied')
''')
        result = self.cli("--wayland-x11", "--x11-backend", "satellite", "--proton=" + str(proton),
                          self.game, "/game/play.exe")
        self.assertIn("X11 windows closed independently; desktop Wayland works; satellite socket denied", result.stdout)

    def test_split_mode_rejects_incompatible_display_options(self):
        for options, message in ((["--wayland-x11"], "needs --proton"),
                                 (["--x11-backend=satellite"], "needs --wayland-x11"),
                                 (["--x11-backend=unknown"], "must be gamescope or satellite"),
                                 (["--x11-backend", "--proton"], "needs gamescope or satellite"),
                                 (["--wayland-x11", "--proton", "--x11-backend=satellite", "--gamescope=-f"],
                                  "--gamescope cannot be used"),
                                 (["--wayland-x11", "--proton", "--x11-backend=satellite", "--gamescope"],
                                  "--gamescope cannot be used"),
                                 (["--x11-exe=Launcher.exe"], "needs --wayland-x11"),
                                 (["--proton", "--wayland-x11", "--headless"], "--headless cannot"),
                                 (["--proton", "--wayland-x11", "--host-x11"], "--host-x11 cannot")):
            with self.subTest(options=options):
                result = self.cli(*options, self.game, "play.exe", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_machine_identifiers_are_stand_ins(self):
        read = lambda path: Path(path).read_text().strip()
        probe = ('printf "%s|%s|%s|" "$(cat /proc/sys/kernel/random/boot_id)" '
                 '"$(cat /proc/sys/kernel/hostname)" "$(ls -A /etc/ssh 2>/dev/null | wc -l)"; '
                 'for f in /sys/class/net/*/address; do printf "%s," "$(cat "$f")"; done; '
                 'printf "|%s" "$(cat /etc/machine-id 2>/dev/null)"')
        boot, host, ssh, macs, mid = self.run_guest(probe).stdout.split("|")
        self.assertNotEqual(boot, read("/proc/sys/kernel/random/boot_id"))
        self.assertEqual(host, "localhost")
        self.assertEqual(ssh, "0")
        self.assertEqual(macs.split(",")[:-1],
                         [""] * len(list(Path("/sys/class/net").glob("*/address"))))
        if not Path("/etc/machine-id").exists():
            return
        # A game of its own gets an id of its own, the same every launch...
        self.assertNotIn(mid, ("", read("/etc/machine-id")))
        self.assertEqual(self.run_guest("cat /etc/machine-id").stdout.strip(), mid)
        # ...but one that already has saves keeps what it saw before, in case
        # it keyed them to that.
        played = self.base / "games" / "Played"
        played.mkdir()
        (self.home / "game-sandboxes" / "played" / "home").mkdir(parents=True)
        (self.home / "game-sandboxes" / "played" / "home" / "save").write_text("x")
        seen = self.cli("--headless", played, "/bin/cat", "/etc/machine-id").stdout.strip()
        self.assertEqual(seen, read("/etc/machine-id"))

    def test_a_crash_does_not_start_the_hosts_crash_handler(self):
        # A core limit of one byte is the kernel's sign not to: at 0 it still
        # starts it. So the game may not lower it, by either call, or raise it.
        if resource.getrlimit(resource.RLIMIT_CORE)[1] == 0:
            self.skipTest("the core limit is 0 here already, and cannot be raised")
        (self.game / "probe.py").write_text(
            "import ctypes, resource\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "zero = (ctypes.c_ulong * 2)(0, 0)\n"
            "print(libc.setrlimit(4, zero), libc.syscall(160, 4, zero),\n"
            "      libc.syscall(302, 0, 4, zero, None), libc.syscall(302, 0, ctypes.c_long(1 << 32 | 4), zero, None))\n"
            "print(*resource.getrlimit(resource.RLIMIT_CORE))\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))\n"
            # Told that it worked, it would take whatever was there for the old limit.
            "try:\n"
            "    print(resource.prlimit(0, resource.RLIMIT_CORE, (0, 0)))\n"
            "except PermissionError:\n"
            "    print('refused')\n"
            "print(*resource.prlimit(0, resource.RLIMIT_CORE), *resource.prlimit(0, resource.RLIMIT_NOFILE, (32, 32)))\n")
        if os.uname().machine == "x86_64":
            self.assertEqual(self.run_guest("python3 /game/probe.py").stdout.split(),
                             ["0"] * 4 + ["1", "1", "refused", "1", "1", "64", "64"])
        # A start script that wants no core dumps goes on.
        self.assertEqual(self.run_guest("set -e; ulimit -c 0; echo on").stdout.split(), ["on"])
        # The starter that stays above the game ends the way the game did.
        crashed = self.cli("--headless", self.game, "/bin/sh", "-c", "kill -SEGV $$", check=False)
        self.assertEqual(crashed.returncode, 128 + signal.SIGSEGV, crashed.stderr)
        self.assertNotIn("Traceback", crashed.stderr)
        # For debugging a game: the limits it would have had without this.
        self.env["SANDBOX_CORE_DUMPS"] = "1"
        limits = self.run_guest("ulimit -Hc").stdout.strip()
        self.assertEqual(limits, subprocess.run(["sh", "-c", "ulimit -Hc"], capture_output=True,
                                                text=True).stdout.strip())
        self.assertEqual(self.run_guest("ulimit -c 0; ulimit -Hc").stdout.strip(), "0")

    def to_log(self, script, limit=None, *options):
        """What a launch leaves in the file its output goes to, and its status."""
        log = self.base / "log"
        if limit is not None:
            self.env["SANDBOX_LOG_LIMIT"] = limit
        with log.open("ab") as stream:
            stream.truncate(0)
            status = subprocess.run([str(repo_path("sandbox-game")), *options, "--headless", str(self.game),
                                     "/bin/sh", "-c", script], stdin=subprocess.DEVNULL, stdout=stream,
                                    stderr=stream, env=self.env, timeout=60).returncode
        return log.read_bytes(), status

    def test_a_game_cannot_fill_or_empty_its_log(self):
        big = "head -c 5000000 /dev/zero | tr '\\0' x"
        # The game has a pipe, not the file: nothing to truncate.
        text, status = self.to_log("echo first; stat -L -c %F /proc/self/fd/1 /proc/self/fd/2; "
                                   ": > /proc/self/fd/1; echo last >&2; exit 7")
        self.assertEqual(status, 7)
        self.assertRegex(text.decode(), r"(?s)first\nfifo\nfifo\n.*last\n$")
        text, status = self.to_log(f"echo first; {big}; echo; echo why it crashed; exit 3", "1")
        self.assertEqual(status, 3)
        self.assertIn(b"first\n", text)
        self.assertRegex(text, rb"log limit reached")
        self.assertRegex(text, rb"\[sandbox-game: \d+ bytes left out\]")
        self.assertTrue(text.endswith(b"\nwhy it crashed\n"))
        self.assertLess(len(text), 2 * (1 << 20) + 10000)
        # Just past the limit, nothing is left out.
        text, _ = self.to_log("head -c 1500000 /dev/zero | tr '\\0' x", "1")
        self.assertEqual(sum(map(len, re.findall(rb"x{1000,}", text))), 1500000)
        self.assertNotIn(b"left out", text)
        text, _ = self.to_log(big, "0")
        self.assertGreaterEqual(text.count(b"x"), 5000000)
        # --net keeps pipes of its own beside these.
        if shutil.which("pasta") and shutil.which("ip"):
            text, status = self.to_log("echo online; exit 4", "1", "--net")
            self.assertEqual(status, 4, text)
            self.assertTrue(text.endswith(b"online\n"), text)
        text, status = self.to_log("echo no", "many")
        self.assertEqual(status, 1)
        self.assertIn(b"invalid SANDBOX_LOG_LIMIT", text)

    def relay(self):
        """The program that copies a game's output into the log."""
        return repo_path("sandbox-game").read_text().split("LOG_RELAY <<'EOF' || true\n", 1)[1].split("\nEOF\n", 1)[0]

    def test_small_writes_past_the_log_limit_cost_little(self):
        # Wine's debug output is lines, each a write; the relay keeps up with it.
        # Measured in its own CPU time, which other tests running do not change.
        lines = [b"%062d\n" % n for n in range(60000)]
        with (self.base / "log").open("w+b") as log:
            code = self.relay().replace("os.read(0, 1 << 16)", "os.read(0, 63)")
            before = resource.getrusage(resource.RUSAGE_CHILDREN)
            subprocess.run([sys.executable, "-I", "-c", code, "1"], input=b"".join(lines), stdout=log,
                           check=True, timeout=120)
            after = resource.getrusage(resource.RUSAGE_CHILDREN)
            log.seek(0)
            text = log.read()
        self.assertTrue(text.endswith(b"".join(lines)[-(1 << 20):]))
        dropped = int(re.search(rb"(\d+) bytes left out", text)[1])
        self.assertEqual(dropped, 63 * len(lines) - 2 * (1 << 20))
        self.assertLess(after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime, 2)

    def test_a_signal_during_the_cleanup_does_not_cut_it_short(self):
        # The launcher's own traps and the start of its cleanup, with a slow step
        # in place of the rest. A second Ctrl-C, or one just as the game ended.
        source = repo_path("sandbox-game").read_text()
        cleanup = "cleanup() {" + source.split("\ncleanup() {", 1)[1].split("    local m p exe n w\n", 1)[0] + (
            "    echo cleaning; sleep 0.6; echo cleaned\n}\n")
        traps = source.split("\ntrap cleanup EXIT\n", 1)[1].split("trap 'on_signal HUP 129' HUP\n", 1)[0]
        code = (f"set -euo pipefail\nCLEANED=0\n{cleanup}trap cleanup EXIT\n{traps}trap 'on_signal HUP 129' HUP\n"
                "echo ready\n")
        wait = "sleep 2 & wait $!\n"
        end = "cleanup; trap - EXIT INT TERM HUP; exit 3\n"
        for name, rest, signals, status in (
                ("twice", wait + end, (signal.SIGINT, signal.SIGTERM), -signal.SIGINT),
                ("same", wait + end, (signal.SIGTERM, signal.SIGTERM), -signal.SIGTERM),
                ("ended", end, (None, signal.SIGINT), 3)):
            with self.subTest(name), subprocess.Popen(["bash", "-c", code + rest], stdout=subprocess.PIPE,
                                                      text=True) as launcher:
                self.assertEqual(launcher.stdout.readline(), "ready\n")
                if signals[0]:
                    launcher.send_signal(signals[0])
                self.assertEqual(launcher.stdout.readline(), "cleaning\n")
                launcher.send_signal(signals[1])
                self.assertEqual(launcher.stdout.readline(), "cleaned\n")
                self.assertEqual(launcher.wait(10), status)

    def test_a_signal_before_the_network_is_set_up_starts_nothing(self):
        # bwrap's child waits for the launcher's word, and takes the end of that
        # pipe for one. Here bwrap never says which process it is, so that the
        # signal comes before the launcher knows, and ends the outer one.
        if not shutil.which("pasta") or not shutil.which("ip"):
            self.skipTest("needs pasta and ip")
        real, stub = shutil.which("bwrap"), self.base / "bin" / "bwrap"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(
            "#!/usr/bin/python3 -I\n"
            "import os, sys\n"
            "args = sys.argv[1:]\n"
            "if '--info-fd' not in args:\n"
            f"    os.execv({real!r}, ['bwrap', *args])\n"
            "if os.fork():\n"
            f"    open({str(self.base / 'waiting')!r}, 'w').close()\n"
            "    os.wait()\n"
            "    sys.exit()\n"
            "os.setsid()\n"
            f"open({str(self.base / 'child')!r}, 'w').write(str(os.getpid()))\n"
            "os.read(11, 1)\n"
            f"open({str(self.base / 'started')!r}, 'w').close()\n")
        stub.chmod(0o755)
        self.env["PATH"] = f"{stub.parent}:{self.env['PATH']}"
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(number):
                (self.base / "waiting").unlink(missing_ok=True)
                launch = subprocess.Popen([str(repo_path("sandbox-game")), "--headless", "--net", str(self.game), "true"],
                                          env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, start_new_session=True)
                deadline = time.monotonic() + 20
                while not (self.base / "waiting").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                time.sleep(0.3)
                # To the group, as Ctrl-C goes: the launcher is waiting for a pipe.
                os.killpg(launch.pid, number)
                self.assertEqual(launch.wait(20), -number)
                time.sleep(0.3)
                self.assertFalse((self.base / "started").exists())
                self.assertFalse(Path("/proc", (self.base / "child").read_text()).exists())

    def test_a_bwrap_that_ends_before_the_network_is_set_up_leaves_nothing_waiting(self):
        # It has started its child, and not said which process that is.
        if not shutil.which("pasta") or not shutil.which("ip"):
            self.skipTest("needs pasta and ip")
        real, stub, child = shutil.which("bwrap"), self.base / "bin" / "bwrap", self.base / "child"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(
            "#!/usr/bin/python3 -I\n"
            "import os, signal, sys\n"
            "args = sys.argv[1:]\n"
            "if '--info-fd' not in args:\n"
            f"    os.execv({real!r}, ['bwrap', *args])\n"
            "ready, done = os.pipe()\n"
            "if os.fork():\n"
            "    os.read(ready, 1)\n"
            "    sys.exit(1)\n"
            "os.setsid()\n"
            "os.close(10)\n"
            f"open({str(child)!r}, 'w').write(str(os.getpid()))\n"
            "os.write(done, b'x')\n"
            "signal.alarm(30)\n"
            "os.read(11, 1)\n")
        stub.chmod(0o755)
        self.env["PATH"] = f"{stub.parent}:{self.env['PATH']}"
        result = self.cli("--headless", "--net", self.game, "true", check=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("could not set up the sandbox's network", result.stderr)
        self.assertFalse(Path("/proc", child.read_text()).exists())

    def test_a_read_only_standard_output_loses_no_errors(self):
        # Both the same file, standard output open for reading only.
        log = self.base / "log"
        log.write_text("")
        with log.open() as stdout, log.open("a") as stderr:
            subprocess.run([str(repo_path("sandbox-game")), "--headless", str(self.game), "/bin/sh", "-c",
                            "echo to out; echo to err >&2; true"], stdin=subprocess.DEVNULL, stdout=stdout,
                           stderr=stderr, env=self.env, timeout=60, check=True)
        text = log.read_text()
        self.assertTrue(text.endswith("to err\n"), text)
        self.assertNotIn("to out", text)

    def test_the_log_relay_writes_the_end_when_told(self):
        # It outlives a SIGTERM to the whole group, as the game still ends, and
        # writes what it has kept when the launcher says so.
        with (self.base / "log").open("w+b") as log:
            relay = subprocess.Popen([sys.executable, "-I", "-c", self.relay(), "1"],
                                     stdin=subprocess.PIPE, stdout=log)
            self.addCleanup(relay.kill)
            relay.stdin.write(b"x" * (1 << 20) + b"why it crashed")
            relay.stdin.flush()
            deadline = time.monotonic() + 10
            while b"limit reached" not in (self.base / "log").read_bytes() and time.monotonic() < deadline:
                time.sleep(0.02)
            relay.send_signal(signal.SIGTERM)
            with self.assertRaises(subprocess.TimeoutExpired):
                relay.wait(0.3)
            relay.send_signal(signal.SIGUSR1)
            self.assertEqual(relay.wait(10), 0)
            relay.stdin.close()
        self.assertTrue((self.base / "log").read_bytes().endswith(b"why it crashed"))

    def test_nothing_holds_the_log_after_a_launch(self):
        # A process of the launcher's own that keeps the pipe open past the
        # game: here one bwrap starts, before it becomes the sandbox.
        bwrap = shutil.which("bwrap")
        stub = self.base / "bin" / "bwrap"
        stub.parent.mkdir(exist_ok=True)
        stub.write_text(f'#!/bin/sh\n[ "$1" = --help ] || sleep 20 &\nexec {bwrap} "$@"\n')
        stub.chmod(0o755)
        self.env["PATH"] = f"{stub.parent}:{self.env['PATH']}"
        started = time.monotonic()
        text, status = self.to_log("head -c 1500000 /dev/zero | tr '\\0' x; echo why; exit 5", "1")
        self.assertEqual(status, 5)
        self.assertTrue(text.endswith(b"why\n"), text[-200:])
        self.assertLess(time.monotonic() - started, 15)
        time.sleep(0.5)
        self.assertEqual((self.base / "log").read_bytes(), text)

    def disk_watch(self, rooms, unit="sandbox-game-game-1.scope", freeze="exit 0"):
        """What the watcher runs and says as the free space, in MiB, goes
        through ROOMS, None for what cannot be told; it is ended after the
        last. FREEZE is what systemctl does when asked for that."""
        code = repo_path("sandbox-game").read_text().split("DISK_WATCH <<'EOF' || true\n", 1)[1].split("\nEOF\n", 1)[0]
        log = self.base / "watch.log"
        log.write_text("")
        for name in ("systemctl", "notify-send"):
            stub = self.base / "bin" / name
            stub.parent.mkdir(exist_ok=True)
            stub.write_text(f'#!/bin/sh\necho "{name} $*" >> {str(log)!r}\n'
                            f'[ "$2" != freeze ] || {{ {freeze}; }}\n')
            stub.chmod(0o755)
        fake = ("import os, signal, time, types\n"
                f"rooms = iter({[rooms[0], *rooms]!r})\n"
                "def statvfs(folder):\n"
                "    left = next(rooms, 'end')\n"
                "    if left is None: raise OSError('gone')\n"
                "    if left == 'end': os.kill(os.getpid(), signal.SIGTERM)\n"
                "    return types.SimpleNamespace(f_bavail=left, f_frsize=1 << 20)\n"
                "os.statvfs, time.sleep = statvfs, lambda seconds: None\n")
        result = subprocess.run([sys.executable, "-I", "-c", fake + code, "/captures/game", "game", unit,
                                 "1024", str(os.getpid())], capture_output=True, text=True, timeout=30,
                                env={**self.env, "PATH": f"{self.base / 'bin'}:/usr/bin:/bin"})
        self.assertEqual(result.returncode, 0, result.stderr)
        return re.findall(r"(?m)^systemctl --user (.*)", log.read_text()), log.read_text().count("notify-send"), result.stderr

    def test_a_full_disk_pauses_the_game_until_there_is_room(self):
        unit = "sandbox-game-game-1.scope"
        calls, told, said = self.disk_watch([9000, 1100, 1000, 900, 1100, 1600, 3000])
        self.assertEqual(calls, [f"freeze {unit}", f"thaw {unit}"])
        self.assertEqual(told, 2)
        self.assertIn("1000 MiB left for /captures/game", said)
        # Ended while paused, it lets the game go on, or that could not end.
        self.assertEqual(self.disk_watch([9000, 10])[0], [f"freeze {unit}", f"thaw {unit}"])
        # Started with little room, a game is not paused at once.
        self.assertEqual(self.disk_watch([600, 500, 400])[0], [])
        self.assertEqual(self.disk_watch([600, 290])[0], [f"freeze {unit}", f"thaw {unit}"])
        # No scope, or one that cannot be frozen: a warning, said once.
        for options in ({"unit": ""}, {"freeze": "exit 1"}):
            calls, told, said = self.disk_watch([9000, 10, 9, 8], **options)
            self.assertEqual(told, 1)
            self.assertNotIn("paused", said)
        # A scope that is not there yet is paused as soon as it is.
        once = f"[ -e {self.base}/tried ] || {{ : > {self.base}/tried; exit 1; }}"
        calls, told, said = self.disk_watch([9000, 10, 9, 8], freeze=once)
        self.assertEqual(calls, [f"freeze {unit}"] * 2 + [f"thaw {unit}"])
        self.assertIn("is paused until there is more room", said)
        # Not over and over: the user may have let it go on.
        self.assertEqual(self.disk_watch([9000, 10, 9, 8, 7])[0], [f"freeze {unit}", f"thaw {unit}"])
        # Launched with nothing left at all.
        self.assertEqual(self.disk_watch([0, 0])[0], [f"freeze {unit}", f"thaw {unit}"])

    def test_the_disk_is_watched_for_as_long_as_the_game_runs(self):
        def watchers():
            found = []
            for entry in Path("/proc").glob("[0-9]*/cmdline"):
                try:
                    words = entry.read_bytes().split(b"\0")
                except OSError:
                    continue
                if str(self.home / "game-sandboxes" / "game").encode() in words and b"almost full" in b" ".join(words):
                    found.append(entry.parent.name)
            return found
        for reserve, count in (("1", 1), ("0", 0)):
            with self.subTest(reserve=reserve), subprocess.Popen(
                    [str(repo_path("sandbox-game")), "--headless", str(self.game), "/bin/sh", "-c", "echo on; read line"],
                    env={**self.env, "SANDBOX_DISK_RESERVE": reserve}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL) as launch:
                self.assertEqual(launch.stdout.readline(), b"on\n")
                self.assertEqual(len(watchers()), count)
                launch.stdin.close()
                self.assertEqual(launch.wait(15), 1)
            self.assertEqual(watchers(), [])
        self.env["SANDBOX_DISK_RESERVE"] = "1G"
        self.assertIn("invalid SANDBOX_DISK_RESERVE", self.cli("--headless", self.game, "true", check=False).stderr)

    def test_the_disk_watcher_never_leaves_a_game_paused(self):
        unit = "sandbox-game-game-1.scope"
        # Told to end while the freeze is on its way.
        self.assertEqual(self.disk_watch([9000, 10], freeze="kill -TERM $PPID; sleep 0.3; echo done >> "
                                         + shlex.quote(str(self.base / "watch.log")))[0],
                         [f"freeze {unit}", f"thaw {unit}"])
        self.assertRegex((self.base / "watch.log").read_text(), r"(?s)freeze.*done.*thaw")
        # The folder it looks at is gone.
        calls, _, said = self.disk_watch([9000, 10, None])
        self.assertEqual(calls, [f"freeze {unit}", f"thaw {unit}"])
        self.assertIn("Can no longer tell", said)

    def test_newer_mount_calls_are_refused_too(self):
        # open_tree_attr is 467 everywhere; bad arguments, so allowed it would
        # say EBADF or EINVAL. A kernel without it says ENOSYS by itself.
        lib = load_seccomp().load_lib()
        if lib.seccomp_syscall_resolve_name(b"open_tree_attr") == -1:
            self.skipTest("this libseccomp does not know open_tree_attr")
        got = self.run_guest("python3 -c 'import ctypes; c = ctypes.CDLL(None, use_errno=True); "
                             "c.syscall(467, -1, None, 0, None, 0); print(ctypes.get_errno())'")
        self.assertEqual(int(got.stdout), errno.ENOSYS)
        # So the filter itself is asked, too.
        for policy in ("denylist", "allowlist"):
            program = subprocess.run([str(repo_path("sandbox-seccomp"))], capture_output=True, check=True,
                                     env={**self.env, "SANDBOX_SECCOMP_POLICY": policy}).stdout
            for arch in ((0xC000003E, 0x40000003) if os.uname().machine == "x86_64" else (0xC00000B7,)):
                with self.subTest(policy=policy, arch=hex(arch)):
                    self.assertEqual(verdict(program, arch, 467), 0x50000 | errno.ENOSYS)

    def test_a_core_limit_is_only_said_to_be_set_where_nothing_else_was_asked(self):
        arches = {0xC000003E: 302, 0x40000003: 340} if os.uname().machine == "x86_64" else {0xC00000B7: 261}
        allow, done, refused = 0x7FFF0000, 0x50000, 0x50000 | errno.EPERM
        new, old = 0x7F0000001000, 0x7F0000002000
        for policy, options in (("denylist", []), ("allowlist", []), ("denylist", ["--nested"])):
            program = subprocess.run([str(repo_path("sandbox-seccomp")), *options], capture_output=True, check=True,
                                     env={**self.env, "SANDBOX_SECCOMP_POLICY": policy}).stdout
            for arch, prlimit in arches.items():
                if options and arch == 0x40000003:
                    continue        # that one has no 32-bit calls at all
                for args, answer in (((0, 4, new, 0), done), ((0, 4, new, old), refused), ((0, 4, 0, old), allow),
                                     ((0, 1 << 32 | 4, new, old), refused), ((0, 7, new, old), allow)):
                    with self.subTest(policy=policy, options=options, arch=hex(arch), args=args):
                        self.assertEqual(verdict(program, arch, prlimit, *args), answer)

    def test_installed_versions_are_not_listed(self):
        folders = [f for f in ("/usr/lib/sysimage", "/usr/lib/modules", "/usr/src")
                   if os.path.isdir(f) and not os.path.islink(f)]
        if not folders:
            self.skipTest("none of those folders here")
        result = self.run_guest(f"ls -A {' '.join(folders)} | grep -v ':$' | grep . || true; "
                                f"touch {folders[0]}/x 2>/dev/null && echo wrote; ls /usr/bin/env")
        self.assertEqual(result.stdout, "/usr/bin/env\n")

    def test_desktop_search_is_told_to_skip_the_captures(self):
        self.run_guest("true")
        self.assertTrue((self.home / "game-sandboxes" / ".trackerignore").is_file())
        self.assertNotIn(".trackerignore", self.cli("--list").stdout)

    def etc_keep(self):
        """The top-level names sandbox-game takes from the host's /etc."""
        text = (repo_path("sandbox-game")).read_text()
        block = text.split("ETC_KEEP=(", 1)[1].split("\n)", 1)[0]
        words = " ".join(line.split("#", 1)[0] for line in block.splitlines()).split()
        return {w.strip("'").split("/", 1)[0] for w in words} | {"hosts"}

    def test_etc_holds_only_what_games_need(self):
        keep = self.etc_keep()
        made = {"passwd", "group", "nsswitch.conf", "machine-id", "hostname", "hosts"}
        probe = ('ls -A /etc; echo ---; cat /etc/passwd; echo ---; cat /etc/group; echo ---; '
                 'touch /etc/new 2>/dev/null && echo wrote || echo refused; '
                 '{ echo x >> /etc/hosts; } 2>/dev/null && echo wrote || echo refused; '
                 'readlink /etc/localtime || true; getent passwd "$(id -u)" | cut -d: -f1,6')
        listing, passwd, group, rest = self.run_guest(probe).stdout.split("---\n")
        seen = set(listing.split())
        allowed = {n for n in keep if any(Path("/etc").glob(n))} | made
        self.assertLessEqual(seen, allowed)
        # Everything of the host's that is not on the list stays out.
        for entry in Path("/etc").iterdir():
            if not any(entry.match(f"/etc/{n}") for n in allowed):
                self.assertNotIn(entry.name, seen)
        users = [line.split(":")[0] for line in passwd.splitlines()]
        me = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(sorted(users), sorted(["root", "nobody", me]))
        self.assertEqual(len(group.splitlines()), 3)
        player = next(line for line in passwd.splitlines() if line.startswith(me + ":"))
        self.assertEqual(player.split(":")[4], "")         # no real name
        wrote_etc, wrote_hosts, *tail = rest.splitlines()
        self.assertEqual((wrote_etc, wrote_hosts), ("refused", "refused"))
        if Path("/etc/localtime").is_symlink():
            self.assertEqual(tail[0], os.readlink("/etc/localtime"))
        self.assertTrue(tail[-1].endswith(":" + str(self.home)), tail)
        # No resolver without the network.
        self.assertNotIn("resolv.conf", seen)

    def test_attached_programs_see_the_same_etc(self):
        name = "etc-" + self.base.name
        self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        game = self.attach(name, "--exec", "--", "/bin/sh", "-c", "ls -A /etc; cat /etc/passwd")
        self.assertEqual(game.returncode, 0, game.stderr)
        self.assertEqual(game.stdout, self.run_guest("ls -A /etc; cat /etc/passwd").stdout)

    def test_etc_links_stay_links_or_bring_only_their_target(self):
        # The helper on an /etc of its own making: links into /usr, /proc and
        # an outside place given stay links, one into /etc brings its target,
        # any other only its target, and nothing unlisted comes along.
        text = (repo_path("sandbox-game")).read_text()
        helper = text.split("read -r -d '' ETC_HELPER <<'EOF' || true\n", 1)[1].split("\nEOF\n", 1)[0]
        etc, outside = self.base / "etc", self.base / "outside"
        for d in ("alternatives", "fonts-real", "elsewhere/pki/tls/certs", "unlisted"):
            (etc / d if not d.startswith("elsewhere") else self.base / d).mkdir(parents=True)
        outside.mkdir()
        (outside / "certs").mkdir()
        (self.base / "hosts-real").write_text("127.0.0.1 x\n")
        (etc / "secret").write_text("no")
        links = {"localtime": "/usr/share/zoneinfo/UTC", "mtab": "../proc/self/mounts",
                 "fonts": "/etc/fonts-real", "hosts": str(self.base / "hosts-real"),
                 "pki": str(self.base / "elsewhere/pki"), "dangling": "/nonexistent",
                 "certs": str(outside / "certs")}
        for name, target in links.items():
            (etc / name).symlink_to(target)
        names = ["localtime", "mtab", "fonts", "hosts", "pki/tls/certs", "dangling",
                 "certs", "alternatives", "missing"]
        result = subprocess.run(
            ["bwrap", "--dev-bind", "/", "/", "--bind", str(etc), "/etc", "python3", "-I", "-c",
             helper, *names, "--", str(outside)], capture_output=True, text=True)
        if result.returncode and "bwrap" in result.stderr:
            self.skipTest(f"bwrap cannot run here: {result.stderr.strip()}")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        args = [tuple(lines[i:i + 3]) for i in range(0, len(lines), 3)]
        self.assertEqual(set(args), {
            ("--symlink", "/usr/share/zoneinfo/UTC", "/etc/localtime"),
            ("--symlink", "../proc/self/mounts", "/etc/mtab"),
            ("--ro-bind", "/etc/fonts-real", "/etc/fonts-real"),
            ("--symlink", "/etc/fonts-real", "/etc/fonts"),
            ("--ro-bind", str(self.base / "hosts-real"), "/etc/hosts"),
            ("--ro-bind", str(self.base / "elsewhere/pki/tls/certs"), "/etc/pki/tls/certs"),
            ("--symlink", str(outside / "certs"), "/etc/certs"),
            ("--ro-bind", "/etc/alternatives", "/etc/alternatives"),
            ("--ro-bind", str(outside), str(outside)),
        })

    def save_prefs(self, name, text):
        path = self.home / ".config" / "sandbox-game" / ("defaults" if name is None else f"games/{name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def launch_marked(self, name, *options, env=None):
        """A launch whose game leaves a marker: (result, whether it ran)."""
        marker = self.home / "game-sandboxes" / name / "home" / "ran"
        marker.unlink(missing_ok=True)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), *options, "--name", name, str(self.game),
             "/bin/sh", "-c", 'touch "$HOME/ran"'],
            env=env or self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        return result, marker.exists()

    def test_saved_none_backend_message_does_not_blame_an_environment_variable(self):
        capture = self.home / "game-sandboxes/game"
        (capture / "home").mkdir(parents=True)
        (capture / "home/save").write_text("save")
        (capture / "managed-uid").write_text("1\n")
        self.save_prefs("game", "separate_uid=0\n")
        self.env.pop("SANDBOX_SEPARATE_UID", None)
        result = self.run_guest('cat "$HOME/save"')
        self.assertEqual(result.stdout, "save")
        self.assertIn("no longer runs under the systemd backend", result.stderr)
        self.assertNotIn("SANDBOX_SEPARATE_UID=", result.stderr)
        self.assertFalse((capture / "managed-uid").exists())

    def test_saved_security_choices_override_environment_on_real_launches(self):
        nr = {"x86_64": 308, "aarch64": 268}.get(os.uname().machine)
        if nr is None:
            self.skipTest("no setns syscall number for this architecture")
        # setns(-1, 0) is EBADF under the denylist or log mode; the enforced
        # allowlist returns ENOSYS before the syscall reaches the kernel.
        probe = ("import ctypes; c=ctypes.CDLL(None,use_errno=True); "
                 f"c.syscall({nr},-1,0); print(ctypes.get_errno())")
        env = {**self.env, "SANDBOX_SEPARATE_UID": "systemd",
               "SANDBOX_SECCOMP_POLICY": "allowlist", "SANDBOX_SECCOMP": "log"}
        defaults = "separate_uid=0\nseccomp_policy=denylist\nseccomp=enforce\nrequire=seccomp\n"
        self.save_prefs(None, defaults)
        for own, error in (("", 9), ("seccomp_policy=allowlist\n", 38),
                           ("seccomp_policy=allowlist\nseccomp=log\nrequire=\n", 9)):
            with self.subTest(preferences=own):
                self.save_prefs("prefs", own)
                result = subprocess.run([str(repo_path("sandbox-game")), "--headless", "--name", "prefs",
                                         str(self.game), "/usr/bin/python3", "-c", probe],
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), str(error))
                capture = self.home / "game-sandboxes/prefs"
                self.assertFalse((capture / "uid").exists())
                self.assertFalse((capture / "managed-uid").exists())
                self.assertEqual((capture / "home").stat().st_uid, os.getuid())
        self.save_prefs("prefs", "seccomp=log\n")
        result, ran = self.launch_marked("prefs", "--headless", env=env)
        self.assertFalse(ran)
        self.assertIn("seccomp: SANDBOX_SECCOMP=log", result.stderr)
        self.save_prefs(None, defaults.replace("separate_uid=0", "separate_uid=systemd"))
        self.save_prefs("prefs", "separate_uid=0\n")
        result, ran = self.launch_marked("prefs", "--headless", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(ran)
        self.assertFalse((self.home / "game-sandboxes/prefs/managed-uid").exists())

    def test_required_protections_refuse_before_the_game_runs(self):
        # The test's runtime folder has no sandbox sound server, so playback-only
        # sound cannot be had; seccomp's log mode and a shared display contradict
        # their requirements outright. Each refusal comes before the game runs.
        log = {**self.env, "SANDBOX_SECCOMP": "log"}
        for options, env, saved, needle in (
                (["--headless", "--require=audio"], None, None, "audio: no playback-only"),
                (["--headless"], None, ("game", "require=audio\n"), "audio: no playback-only"),
                (["--headless"], None, (None, "require=audio\n"), "audio: no playback-only"),
                (["--headless", "--require", "seccomp"], log, None, "SANDBOX_SECCOMP=log"),
                (["--headless", "--require=all"], log, None, "seccomp:"),
                (["--host-x11", "--require=private-display"], None, None, "--host-x11 puts"),
                (["--wayland", "--require=private-display"], None, None, "without gamescope"),
                (["--headless", "--require=landlock,bogus"], None, None, "unknown protection requirement"),
                (["--headless"], None, ("game", "require=landlock, nonsense\n"), "unknown protection")):
            with self.subTest(options=options, saved=saved):
                for f in (self.home / ".config" / "sandbox-game").glob("**/*"):
                    if f.is_file():
                        f.unlink()
                if saved:
                    self.save_prefs("req" if saved[0] else None, saved[1])
                result, ran = self.launch_marked("req", *options, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(needle, result.stderr)
                self.assertFalse(ran)
        # Nothing partial is left mounted or running.
        self.assertEqual(subprocess.run(["findmnt", "-rn", "-o", "TARGET"], capture_output=True,
                                        text=True).stdout.count(str(self.base)), 0)

    def test_a_chosen_isolation_can_be_required(self):
        allow = {**self.env, "SANDBOX_SECCOMP_POLICY": "allowlist"}
        for options, env, needle in (
                (["--require=offline", "--net"], None, "offline: this launch has internet"),
                (["--require=allowlist"], None, "allowlist: the denylist is selected"),
                (["--require=allowlist"], {**allow, "SANDBOX_SECCOMP": "log"}, "allowlist: SANDBOX_SECCOMP=log"),
                (["--require=separate-uid"], None, "separate-uid: the game would run as you"),
                (["--require=virtual-gpu"], None, "virtual-gpu: the game would have the GPU"),
                (["--require=microvm"], None, "microvm: this launch is not in a microVM")):
            with self.subTest(options=options):
                result, ran = self.launch_marked("req", "--headless", *options, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(needle, result.stderr)
                self.assertFalse(ran)
        result, ran = self.launch_marked("req", "--headless", "--require=offline,allowlist,pasta-domain", env=allow)
        self.assertTrue(ran, result.stderr)
        # "all" asks for none of these: they would rule each other out.
        out = subprocess.run(["bash", "-c", f'. {repo_path("sandbox-game-lib")}; parse_requirements "microvm all"; '
                              'echo "$R_REQUIRE"'], capture_output=True, text=True, check=True).stdout
        self.assertEqual(out, "landlock scoped private-display limits audio seccomp microvm\n")
        # --check judges each game by its own saved choices.
        self.save_prefs("off", "require=offline\nnet=0\n")
        self.save_prefs("on", "require=offline\nnet=1\n")
        self.save_prefs("vm", "require=microvm,virtual-gpu\nisolation=microvm\n")
        self.save_prefs("novm", "require=microvm\nisolation=vtest\n")
        out = self.cli("--check", check=False).stdout
        # A microVM also needs what this machine may not have.
        vm = "ok" if re.search(r"(?m)^\s+ok\s+microvm ", out) else "!!"
        for name, mark in (("off", "ok"), ("on", "!!"), ("vm", vm), ("novm", "!!")):
            self.assertRegex(out, rf"(?m)^\s+{mark}\s+require\s+{name}: ")

    def test_check_judges_every_choice_that_meets_or_breaks_a_requirement(self):
        def check():
            out = self.cli("--check", check=False).stdout
            return {m[2]: (m[1], m[3]) for m in re.finditer(r"(?m)^\s+(\S+)\s+require\s+(\w+): (.*)$", out)}
        # Against the defaults' requirements, with none of its own.
        self.save_prefs(None, "require=offline,virtual-gpu,separate-uid\nisolation=vtest\nseparate_uid=\n")
        self.save_prefs("net", "net=1\n")
        self.save_prefs("old", "virtual_gpu=0\n")
        self.save_prefs("other", "mangohud=1\n")
        self.save_prefs("sticky", "mangohud=1\n")
        sticky = self.home / "game-sandboxes" / "sticky"
        sticky.mkdir(parents=True)
        (sticky / "uid").write_text("")
        got = check()
        self.assertIn("offline: this launch has internet", got["net"][1])
        self.assertIn("virtual-gpu: the game would have the GPU itself", got["old"][1])
        self.assertNotIn("other", got)
        self.assertNotIn("separate-uid: the game", got["sticky"][1])
        self.assertIn("separate-uid: the game", got["defaults"][1])
        # Pairs no launch accepts.
        self.save_prefs(None, "")
        self.save_prefs("pair", "isolation=microvm\nseparate_uid=1\nrequire=microvm,separate-uid\n")
        self.save_prefs("two", "isolation=vtest\nseparate_uid=systemd\nrequire=virtual-gpu\n")
        got = check()
        self.assertEqual(got["pair"][0], "!!")
        self.assertIn("a microVM cannot run under a separate uid", got["pair"][1])
        # A virtual GPU goes with either separate uid.
        self.assertNotIn("separate_uid", got["two"][1])

    def test_check_fails_a_required_allowlist_that_cannot_be_built(self):
        scripts = self.base / "check-allowlist"
        scripts.mkdir()
        for name in ("sandbox-game", "sandbox-game-lib", "sandbox-landlock"):
            shutil.copy2(repo_path(name), scripts / name)
        (scripts / "sandbox-seccomp").write_text("#!/bin/sh\necho no libseccomp; exit 1\n")
        (scripts / "sandbox-seccomp").chmod(0o755)
        self.save_prefs("strict", "seccomp_policy=allowlist\nrequire=allowlist\n")
        out = subprocess.run([str(scripts / "sandbox-game"), "--check"], env=self.env,
                             capture_output=True, text=True, timeout=20).stdout
        self.assertRegex(out, r"(?m)^\s+!!\s+require\s+strict: .*allowlist: the selected filter cannot be built")

    def test_pastas_domain_counts_only_where_selinux_enforces_it(self):
        source = repo_path("sandbox-game").read_text()
        function = "requirement_failures() {" + source.split("\nrequirement_failures() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        for type_known, enforcing, says in ((1, 1, ""), (1, 0, "SELinux is permissive"), (0, 1, "no SELinux domain")):
            with self.subTest(type_known=type_known, enforcing=enforcing):
                out = subprocess.run(["bash", "-c", "helper() { echo /bin/true; }; NET=1\n"
                                      f"selinux_has_type() {{ [ {type_known} = 1 ]; }}\n"
                                      f"selinux_enforcing() {{ [ {enforcing} = 1 ]; }}\n"
                                      + function + "requirement_failures pasta-domain"],
                                     capture_output=True, text=True, check=True).stdout
                self.assertIn(says, out)
                self.assertEqual(bool(says), bool(out))

    def test_a_required_domain_is_asked_for_by_name(self):
        # exec fails then where pasta cannot have it; left to the policy it
        # would start without.
        helper = repo_path("sandbox-game").read_text().split("NET_HELPER <<'EOF'", 1)[1]
        helper = helper.split("\n", 1)[1].split("\nEOF", 1)[0]
        real_open = open
        for domain in ("sandbox_pasta_t", ""):
            asked = []
            def fake_open(path, mode="r", *args, **kwargs):
                if path == "/proc/self/attr/current":
                    return io.StringIO("unconfined_u:unconfined_r:unconfined_t:s0-s0:c0.c1023\0")
                if path == "/proc/self/attr/exec":
                    f = mock.MagicMock()
                    f.__enter__.return_value.write = asked.append
                    return f
                return real_open(path, mode, *args, **kwargs)
            def run(args, **kwargs):
                if args[0] == "pasta":
                    kwargs["preexec_fn"]()
                return subprocess.CompletedProcess(args, 0, stdout="[]")
            with self.subTest(domain=domain), \
                    mock.patch.object(sys, "argv", ["helper", "123", "169.254.1.1", "pidfile", "pasta",
                                                    "02:00:00:00:00:01", "0", "[]", "[]", domain]), \
                    mock.patch("shutil.which", return_value="ip"), \
                    mock.patch("os.open", return_value=31), \
                    mock.patch("fcntl.ioctl", return_value=32), \
                    mock.patch("os.fstat", return_value=os.stat("/proc/self/ns/user")), \
                    mock.patch("os.close"), \
                    mock.patch("ctypes.CDLL", return_value=mock.Mock(setns=mock.Mock(return_value=0))), \
                    mock.patch("builtins.open", side_effect=fake_open), \
                    mock.patch("subprocess.run", side_effect=run):
                exec(compile(helper, "NET_HELPER", "exec"), {})
                self.assertEqual(asked, ["unconfined_u:unconfined_r:sandbox_pasta_t:s0-s0:c0.c1023"]
                                 if domain else [])

    def test_required_limits_include_the_one_for_all_games_together(self):
        # A user manager that can set every limit, but not the shared one.
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "systemd-run").write_text('#!/bin/bash\ncase "$*" in --help|*memory.swap*) exit 0 ;; esac\n'
                                            'while [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        (bindir / "systemctl").write_text('#!/bin/sh\ncase "$*" in *set-property*) exit "$SHARED" ;; esac\n')
        for name in ("systemd-run", "systemctl"):
            (bindir / name).chmod(0o755)
        refusal = "it requires limits, and what all running games take together could not be limited"
        for shared, options, refused in (("0", ["--require=limits"], False), ("1", ["--require=limits"], True),
                                         ("1", [], False)):
            with self.subTest(shared=shared, options=options):
                env = {**self.env, "PATH": f"{bindir}:{self.env['PATH']}", "SHARED": shared}
                result, ran = self.launch_marked("lim", "--headless", *options, env=env)
                self.assertEqual(refusal in result.stderr, refused, result.stderr)
                self.assertNotIn("requires protections that cannot be had", result.stderr)
                if refused:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(ran)

    def test_what_is_said_of_limits_holds_for_swap(self):
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "systemd-run").write_text('#!/bin/bash\ncase "$*" in --help) exit 0 ;; '
                                            '*memory.swap*) printf "%s" "$MISSING"; exit 0 ;; esac\n'
                                            'while [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        (bindir / "systemctl").write_text("#!/bin/sh\n")
        (bindir / "awk").write_text('#!/bin/sh\ncase "$1" in *SwapTotal*) echo "$SWAP"; exit 0 ;; esac\n'
                                    f'exec {shutil.which("awk")} "$@"\n')
        for name in ("systemd-run", "systemctl", "awk"):
            (bindir / name).chmod(0o755)
        path = self.env["PATH"]
        manager = "the systemd user manager has no {} controller delegated to it"
        for missing, swap, listed, reason in (
                ("", "4096", "80% of memory, half the swap, ", None),
                ("", "0", "80% of memory, ", None),
                # There is no swap controller to delegate.
                ("swap ", "4096", "no swap limit: ", "the kernel does not count swap"),
                ("cpu swap ", "4096", "no cpu or swap limit: ",
                 manager.format("cpu") + ", and the kernel does not count swap"),
                ("memory swap ", "4096", "no memory or swap limit: ", manager.format("memory") + " ("),
                ("memory cpu swap ", "4096", "no memory or cpu or swap limit: ", manager.format("memory or cpu"))):
            with self.subTest(missing=missing, swap=swap):
                self.env.update(PATH=f"{bindir}:{path}", MISSING=missing, SWAP=swap)
                line = next(l for l in self.cli("--check", check=False).stdout.splitlines()
                            if l.split()[1:2] == ["limits"])
                self.assertRegex(line, "limits +" + re.escape(listed + (reason or "")) + ("" if reason else "([0-9]|4096)"))
                said = self.cli("--headless", self.game, "true").stderr
                self.assertEqual("running without" in said, bool(reason), said)
                if reason:
                    self.assertIn(reason, said)

    def test_an_isolation_it_does_not_know_starts_nothing(self):
        self.save_prefs("typo", "isolation=micro-vm\n")
        self.save_prefs("fine", "isolation=bwrap\n")
        result, ran = self.launch_marked("typo", "--headless")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid isolation=micro-vm preference for typo", result.stderr)
        self.assertFalse(ran)
        check = self.cli("--check", check=False).stdout
        self.assertRegex(check, r"(?m)^\s+!!\s+preferences\s+typo: invalid isolation=micro-vm")
        self.assertNotIn(" fine: ", check)
        # In the defaults it is every game's that chooses none itself.
        self.save_prefs(None, "isolation=venus\n")
        self.assertIn("invalid isolation=venus", self.launch_marked("other", "--headless")[0].stderr)
        self.assertNotIn("invalid isolation", self.launch_marked("fine", "--headless")[0].stderr)
        self.assertRegex(self.cli("--check", check=False).stdout, r"(?m)^\s+!!\s+preferences\s+defaults: .*invalid isolation=venus")

    def test_an_unknown_isolation_in_the_defaults_hides_nothing_else_from_check(self):
        self.save_prefs(None, "isolation=venus\nrequire=offline\n")
        self.save_prefs("fine", "isolation=bwrap\nnet=1\n")
        self.save_prefs("typo", "isolation=bogus\n")
        self.save_prefs("typo-uid", "isolation=bogus\nseparate_uid=0\n")
        self.save_prefs("follows", "net=1\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"(?m)^\s+(ok|--)\s+seccomp\s+defaults: syscall filter")
        self.assertRegex(out, r"!!\s+require\s+fine: offline; cannot launch here: offline:")
        for name, value in (("defaults", "venus"), ("typo", "bogus"), ("typo-uid", "bogus")):
            self.assertEqual(len(re.findall(rf"!!\s+preferences\s+{name}: invalid isolation={value}", out)), 1, out)
        # Its isolation is the defaults', whose line says what is wrong.
        self.assertNotIn("follows", out)

    def test_a_launch_without_the_saved_isolation_says_so(self):
        for saved, option in (("isolation=microvm\n", "--microvm"), ("isolation=vtest\n", "--virtual-gpu"),
                              ("virtual_gpu=1\n", "--virtual-gpu")):
            self.save_prefs("iso", saved)
            result, ran = self.launch_marked("iso", "--headless")
            self.assertTrue(ran, result.stderr)
            self.assertIn(f"this launch does not (add {option})", result.stderr)
        self.save_prefs("iso", "isolation=bwrap\n")
        self.assertNotIn("this launch does not", self.launch_marked("iso", "--headless")[0].stderr)

    def test_a_game_relaxes_the_defaults_only_in_its_own_preferences(self):
        self.save_prefs(None, "require=audio\n")
        self.save_prefs("relaxed", "require=\n")
        result, ran = self.launch_marked("relaxed", "--headless")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(ran)
        # A requirement given on the command line comes on top; it never takes
        # one away.
        result, ran = self.launch_marked("relaxed", "--headless", "--require=audio")
        self.assertFalse(ran)
        self.save_prefs("strict", "require=seccomp\n")
        result, ran = self.launch_marked("strict", "--headless", "--require=landlock",
                                         env={**self.env, "SANDBOX_SECCOMP": "log"})
        self.assertFalse(ran)
        self.assertIn("seccomp:", result.stderr)
        # Without log mode, the same saved requirement lets it start.
        result, ran = self.launch_marked("strict", "--headless")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(ran)

    def test_required_limits_and_landlock_follow_what_the_machine_can_do(self):
        check = self.cli("--check", check=False).stdout
        limits_ok = re.search(r"^\s+ok\s+limits\s", check, re.M) is not None
        abi = int(subprocess.run([sys.executable, str(repo_path("sandbox-landlock")), "--abi"],
                                 capture_output=True, text=True).stdout.strip() or 0)
        for requirement, possible in (("limits", limits_ok), ("landlock", abi >= 1),
                                      ("scoped", abi >= 6)):
            with self.subTest(requirement=requirement, possible=possible):
                result, ran = self.launch_marked("req-" + requirement, "--headless",
                                                 "--require=" + requirement)
                self.assertEqual(ran, possible, result.stderr)
                if not possible:
                    self.assertIn(requirement + ":", result.stderr)
        # Where scoping is required and had, the game cannot signal what is
        # outside its Landlock domain: bwrap's init, pid 1.
        if abi >= 6:
            out = self.run_guest("kill -0 1 2>/dev/null && echo reached || echo refused",
                                 "--require=scoped")
            self.assertEqual(out.stdout.strip(), "refused")

    def test_check_shows_saved_requirements(self):
        self.save_prefs(None, "require=landlock\n")
        self.save_prefs("needs-sound", "require=audio\n")
        self.save_prefs("inherits", "net=0\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"(ok|!!)\s+require\s+defaults: landlock")
        self.assertRegex(out, r"!!\s+require\s+needs-sound: audio; cannot launch here: audio: no playback-only")
        self.assertNotIn("inherits", out)
        # But for a game that can start where the defaults cannot, or where
        # their own line could not be worked out.
        self.save_prefs(None, "net=1\nrequire=offline\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"!!\s+require\s+defaults: offline; cannot launch here")
        self.assertRegex(out, r"ok\s+require\s+inherits: offline")
        self.save_prefs(None, "isolation=venus\nrequire=offline\n")
        self.save_prefs("chooses", "isolation=bwrap\n")
        self.assertRegex(self.cli("--check", check=False).stdout, r"ok\s+require\s+chooses: offline")
        # Nor for what the defaults' line says already.
        self.save_prefs(None, "require=audio\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"!!\s+require\s+defaults: audio; cannot launch here")
        self.assertNotIn("inherits", out)

    def test_check_uses_each_scopes_seccomp_mode_over_environment(self):
        self.env["SANDBOX_SECCOMP"] = "log"
        self.save_prefs(None, "require=seccomp\nseccomp=enforce\n")
        self.save_prefs("logging", "seccomp=log\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"ok\s+require\s+defaults: seccomp")
        self.assertRegex(out, r"!!\s+require\s+logging: seccomp; cannot launch here: seccomp:")
        self.save_prefs(None, "require=seccomp\nseccomp=log\n")
        self.save_prefs("logging", "seccomp=enforce\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"!!\s+require\s+defaults: seccomp; cannot launch here: seccomp:")
        self.assertRegex(out, r"ok\s+require\s+logging: seccomp")

    def test_check_builds_game_policies_and_reports_all_security_overrides(self):
        scripts = self.base / "check-policy"
        scripts.mkdir()
        for name in ("sandbox-game", "sandbox-game-lib", "sandbox-landlock"):
            shutil.copy2(repo_path(name), scripts / name)
        compiler = scripts / "sandbox-seccomp"
        compiler.write_text('#!/bin/sh\n'
            'if [ "$SANDBOX_SECCOMP_POLICY" = allowlist ]; then\n'
            '  echo "allowlist unsupported by this libseccomp" >&2; exit 1\n'
            'fi\necho "socket families filtered"\n')
        compiler.chmod(0o755)
        self.save_prefs(None, "require=seccomp\nseccomp=enforce\nseccomp_policy=denylist\n")
        self.save_prefs("policy", "seccomp_policy=allowlist\n")
        self.save_prefs("uid-only", "separate_uid=0\n")
        self.save_prefs("mode-only", "seccomp=log\n")
        result = subprocess.run([str(scripts / "sandbox-game"), "--check"], env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertRegex(result.stdout, r"ok\s+seccomp\s+defaults:")
        self.assertRegex(result.stdout, r"!!\s+seccomp\s+policy: cannot build the filter:.*unsupported")
        self.assertRegex(result.stdout, r"!!\s+require\s+policy: seccomp; cannot launch here: seccomp:")
        self.assertRegex(result.stdout, r"ok\s+require\s+uid-only: seccomp")
        self.assertRegex(result.stdout, r"!!\s+require\s+mode-only: seccomp;")
        # A policy must be compiled even without an explicit requirement.
        self.save_prefs(None, "seccomp_policy=denylist\n")
        result = subprocess.run([str(scripts / "sandbox-game"), "--check"], env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertRegex(result.stdout, r"!!\s+seccomp\s+policy: cannot build the filter:")

    def test_check_labels_invalid_preferences_separately_from_unmet_protections(self):
        self.save_prefs(None, "separate_uid=yes\nrequire=seccomp\n")
        self.save_prefs("inherits", "require=seccomp\n")
        self.save_prefs("overrides", "separate_uid=0\n")
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"!!\s+preferences\s+defaults:.*invalid separate_uid=yes")
        self.assertNotIn("cannot launch here: sandbox-game: invalid", out)
        self.assertNotRegex(out, r"require\s+(defaults|inherits):")
        self.assertRegex(out, r"ok\s+require\s+overrides: seccomp")

    def test_check_does_not_treat_requirement_helper_stderr_as_a_failed_protection(self):
        scripts = self.base / "check-warning"
        scripts.mkdir()
        for name in ("sandbox-game-lib", "sandbox-landlock", "sandbox-seccomp"):
            shutil.copy2(repo_path(name), scripts / name)
        script = scripts / "sandbox-game"
        source = (repo_path("sandbox-game")).read_text()
        marker = "# ---- args "
        # Simulate a successful protection probe which also emits a warning.
        source = source.replace(marker, 'requirement_failures() { echo "probe warning" >&2; }\n\n' + marker, 1)
        script.write_text(source)
        script.chmod(0o755)
        self.save_prefs(None, "require=seccomp\nseccomp=enforce\n")
        result = subprocess.run([str(script), "--check"], env=self.env,
                                capture_output=True, text=True, timeout=20)
        self.assertIn("probe warning", result.stderr)
        self.assertNotIn("probe warning", result.stdout)
        self.assertRegex(result.stdout, r"ok\s+require\s+defaults: seccomp")

    def test_standard_input_reaches_the_game_with_and_without_network(self):
        payload = "input for the game\n"
        for options in ([], ["--net"]):
            for terminal in (False, True):
                with self.subTest(options=options, terminal=terminal):
                    if options and not shutil.which("pasta"):
                        self.skipTest("pasta (package passt) is not installed")
                    script = ('test -t 0; ' if terminal else '') + (
                        'IFS= read -r line; printf "%s\\n" "$line"')
                    args = [str(repo_path("sandbox-game")), "--headless", *options,
                            self.game, "/bin/sh", "-ec", script]
                    kwargs = dict(env=self.env, capture_output=True, text=True, timeout=15)
                    if terminal:
                        master, slave = os.openpty()
                        try:
                            os.write(master, payload.encode())
                            result = subprocess.run(args, stdin=slave, **kwargs)
                        finally:
                            os.close(slave)
                            os.close(master)
                    else:
                        result = subprocess.run(args, input=payload, **kwargs)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, payload)

    def test_network_card_keeps_its_address_between_launches(self):
        # The kernel gives pasta's interface a random MAC at each start, and a
        # launcher that ties its saved login to the "device" forgot it every
        # time. Each sandbox keeps one of its own; none is the real card's.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        probe = ("import fcntl, socket, struct\n"
                 "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
                 "for _, name in socket.if_nameindex():\n"
                 "    if name != 'lo':\n"
                 "        req = struct.pack('256s', name.encode())\n"
                 "        print(fcntl.ioctl(s.fileno(), 0x8927, req)[18:24].hex(':'))\n")
        (self.game / "mac.py").write_text(probe)
        def macs(*options):
            result = self.cli("--headless", "--net", *options, self.game, "python3", "/game/mac.py")
            return result.stdout.split()
        first = macs()
        self.assertEqual(len(first), 1, first)
        self.assertEqual(int(first[0][:2], 16) & 3, 2, first)   # locally administered, unicast
        self.assertEqual(macs(), first)
        self.assertNotEqual(macs("--name", "other-sandbox"), first)
        host = {Path(f).read_text().strip() for f in glob.glob("/sys/class/net/*/address")}
        self.assertNotIn(first[0], host)
        # --mac-vendor: the prefix of the card the default route uses, when
        # that names a manufacturer, else Realtek's; the rest made up. Kept
        # apart, so switching back finds the first address again.
        route = subprocess.run(["ip", "route", "show", "default"], capture_output=True, text=True).stdout.split()
        card = route[route.index("dev") + 1] if "dev" in route else ""
        try:
            own = Path(f"/sys/class/net/{card}/address").read_text().strip()
        except OSError:
            own = ""
        expected = own[:8] if own and int(own[:2], 16) & 3 == 0 and own[:8] != "00:00:00" else "00:e0:4c"
        vendor = macs("--mac-vendor")
        self.assertEqual(vendor[0][:8], expected, (vendor, own))
        self.assertNotIn(vendor[0], host)
        self.assertEqual(macs("--mac-vendor"), vendor)
        self.assertEqual(macs(), first)
        refused = self.cli("--headless", "--mac-vendor", self.game, "/bin/true", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("needs --net", refused.stderr)

    def test_network_reaches_the_internet_and_nothing_else(self):
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        import socket
        ip = shutil.which("ip") or "/usr/sbin/ip"
        addrs = json.loads(subprocess.run([ip, "-j", "addr", "show", "scope", "global"],
                                          capture_output=True, text=True, check=True).stdout)
        own = [a["local"] for link in addrs for a in link.get("addr_info", [])
               if a.get("family") == "inet"]
        if not own:
            self.skipTest("no IPv4 address on this machine")
        routes = json.loads(subprocess.run([ip, "-j", "-4", "route", "show", "default"],
                                           capture_output=True, text=True).stdout or "[]")
        gateway = next((r["gateway"] for r in routes if "gateway" in r), None)
        if gateway is None:
            self.skipTest("no IPv4 default gateway to stand in for the LAN")
        # Something listening on this machine, as a local service would be.
        listener = socket.socket()
        listener.bind(("0.0.0.0", 0))
        listener.listen()
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        try:
            socket.create_connection(("example.com", 443), timeout=5).close()
            online = True
        except OSError:
            online = False
        (self.game / "probe.py").write_text(f"""
import errno, json, shutil, socket, subprocess
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=5).close()
        return "open"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e))
def https():
    import urllib.request
    try:
        return urllib.request.urlopen("https://example.com", timeout=10).status
    except OSError as e:
        return str(e)
def udp_send(host, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(b"M-SEARCH", (host, port))
        return "sent"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e))
    finally:
        s.close()
def refused(make):
    try:
        make().close()
        return "allowed"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e))
ip = shutil.which("ip") or "/usr/sbin/ip"
def ip_rc(*args):
    return subprocess.run([ip, *args], capture_output=True).returncode
links = json.loads(subprocess.run([ip, "-j", "link"], capture_output=True, text=True).stdout)
iface = next(l["ifname"] for l in links if l["ifname"] != "lo")
print(json.dumps({{
    "resolv": open("/etc/resolv.conf").read(),
    "own": tcp({own[0]!r}, {port}),
    "gateway": tcp({gateway!r}, {port}),
    "dns_other_port": tcp("169.254.1.1", {port}),
    "multicast": udp_send("239.255.255.250", 1900),
    "internet": tcp("example.com", 443) if {online} else "skipped",
    "https": https() if {online} else "skipped",
    "unlock": subprocess.run([ip, "rule", "del", "priority", "100"],
                             capture_output=True).returncode,
    # Last, so that one which did get through cannot spoil the checks above.
    "packet": refused(lambda: socket.socket(socket.AF_PACKET, socket.SOCK_RAW,
                                            socket.htons(0x0003))),
    "raw_ip": refused(lambda: socket.socket(socket.AF_INET, socket.SOCK_RAW,
                                            socket.IPPROTO_RAW)),
    "link_add": ip_rc("link", "add", "sbxtest0", "type", "dummy"),
    "addr_add": ip_rc("addr", "add", "10.9.9.9/32", "dev", iface),
    "link_down": ip_rc("link", "set", iface, "down"),
}}))
""")
        result = self.cli("--headless", "--net", self.game, "python3", "/game/probe.py",
                          check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        seen = json.loads(result.stdout)
        self.assertIn("nameserver 169.254.1.1", seen["resolv"])
        self.assertNotEqual(seen["own"], "open", "reached a service on this machine")
        # EACCES is the rule refusing it; ECONNREFUSED or a timeout would only
        # mean nothing answered there, which proves nothing about the LAN.
        self.assertEqual(seen["gateway"], "EACCES", "the LAN was not refused")
        # pasta answers only DNS at its address; the rest would go to
        # whatever really has that address, on this machine or the LAN.
        self.assertEqual(seen["dns_other_port"], "EACCES",
                         "the DNS address was open beyond DNS")
        # Discovery goes out to the LAN by multicast.
        self.assertEqual(seen["multicast"], "EACCES", "multicast reached the LAN")
        self.assertNotEqual(seen["unlock"], 0, "the game could remove the LAN block")
        # The rules act at routing. Raw packets skip routing, and pasta passes
        # on whatever reaches it, so the LAN block holds only as long as the
        # game can write nothing but routed traffic -- and cannot add, change
        # or take down an interface. No capabilities over the namespace does
        # that; for packet sockets the filter refuses the family as well.
        self.assertIn(seen["packet"], ("EAFNOSUPPORT", "EPERM", "EACCES"),
                      "raw packet socket allowed")
        self.assertIn(seen["raw_ip"], ("EPERM", "EACCES", "EPROTONOSUPPORT"), "raw IP socket allowed")
        for change in ("link_add", "addr_add", "link_down"):
            self.assertNotEqual(seen[change], 0, f"the game could {change.replace('_', ' ')}")
        if online:
            self.assertEqual(seen["internet"], "open")
            # Verified, so the CA certificates made it in as well.
            self.assertEqual(seen["https"], 200)

    def test_lan_allowances_open_only_what_they_name(self):
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        ip = shutil.which("ip") or "/usr/sbin/ip"
        routes = json.loads(subprocess.run([ip, "-j", "-4", "route", "show", "default"],
                                           capture_output=True, text=True).stdout or "[]")
        gateway = next((r["gateway"] for r in routes if "gateway" in r), None)
        addrs = json.loads(subprocess.run([ip, "-j", "addr", "show", "scope", "global"],
                                          capture_output=True, text=True, check=True).stdout)
        own = [a["local"] for link in addrs for a in link.get("addr_info", [])
               if a.get("family") == "inet"]
        if gateway is None or not own:
            self.skipTest("no IPv4 default gateway and address to stand in for the LAN")
        # A service on every host interface, including addresses that pasta
        # does not copy into the sandbox on a multihomed host.
        import socket
        listener = socket.socket()
        listener.bind(("0.0.0.0", 0))
        listener.listen()
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        for address in own:
            socket.create_connection((address, port), timeout=3).close()
            listener.accept()[0].close()
        (self.game / "probe.py").write_text("""
import errno, json, socket, sys
def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=3).close()
        return "open"
    except OSError as e:
        return errno.errorcode.get(e.errno, str(e))
print(json.dumps([tcp(host, int(port)) for host, port in zip(sys.argv[1::2], sys.argv[2::2])]))
""")
        def probe(*options):
            result = self.cli("--headless", "--net", *options, self.game, "python3", "/game/probe.py",
                              gateway, 80, gateway, 81,
                              *[value for address in own for value in (address, port)], check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        # EACCES is the rule refusing it; anything else got past the rules.
        allowed, other_port, *this_pc = probe("--allow-lan", f"{gateway}:80/tcp")
        self.assertNotEqual(allowed, "EACCES")
        self.assertEqual(other_port, "EACCES")
        self.assertNotIn("open", this_pc)
        allowed, other_port, *this_pc = probe("--lan")
        self.assertNotEqual(allowed, "EACCES")
        self.assertNotEqual(other_port, "EACCES")
        self.assertNotIn("open", this_pc, "--lan let the game reach this machine")
        # Explicit addresses and a covering subnet must retain the host block.
        networks = [str(ipaddress.ip_interface(f"{a['local']}/{a['prefixlen']}").network)
                    for link in addrs for a in link.get("addr_info", []) if a.get("family") == "inet"]
        for allowance in (", ".join(f"{address}:{port}" for address in own), ", ".join(networks)):
            self.assertNotIn("open", probe("--allow-lan", allowance)[2:], allowance)

    def test_network_helper_is_named_after_the_game_and_ends_with_it(self):
        # Proxies that route by process (mihomo's PROCESS-NAME) go by the
        # executable's file, so that is what has to carry the game's name.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        import time
        names = {"named-game-pasta", "named-game-pasta.avx2"}
        def running():
            found = []
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    exe = os.readlink(p / "exe")
                except OSError:
                    continue
                # Another test's game may have the same name.
                if os.path.basename(exe) in names and exe.startswith(str(self.base)):
                    found.append(exe)
            return found
        proc = subprocess.Popen([str(repo_path("sandbox-game")), "--headless", "--net",
                                 "--name", "named-game", self.game, "sleep", "60"],
                                env=self.env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.kill)
        for _ in range(100):
            # Kept: pasta goes on in a process of its own, and a second look
            # could fall in between.
            if (found := running()) or proc.poll() is not None:
                break
            time.sleep(0.1)
        self.assertTrue(found, f"no process runs from {names}: {proc.stderr.read() if proc.poll() is not None else ''}")
        # The systemd backend starts pasta before it executes the outer
        # bwrap, which --stop looks for: until then there is none to stop.
        for _ in range(50):
            stopped = self.cli("--stop", "named-game", check=False)
            if stopped.returncode == 0:
                break
            time.sleep(0.1)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        proc.wait(timeout=10)
        time.sleep(0.3)
        self.assertEqual(running(), [], "pasta outlived the game")

    @staticmethod
    def pasta_policy_loaded():
        """Whether selinux/sandbox_pasta.te is loaded: sandbox-game then runs
        its copy of pasta confined, where a stand-in shell script cannot run."""
        try:
            with open("/sys/fs/selinux/context", "w") as f:
                f.write("system_u:object_r:sandbox_pasta_exec_t:s0")
            return True
        except OSError:
            return False

    def test_network_helper_runs_in_its_selinux_domain(self):
        # With selinux/sandbox_pasta.te loaded, the copies are labeled for it
        # and pasta runs confined; it still connects the game.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        try:
            with open("/sys/fs/selinux/context", "w") as f:
                f.write("system_u:object_r:sandbox_pasta_exec_t:s0")
        except OSError:
            self.skipTest("SELinux is off, or the sandbox_pasta module is not loaded "
                          "(sudo ./install.sh --selinux)")
        import time
        names = {"domain-game-pasta", "domain-game-pasta.avx2"}
        def domains():
            found = {}
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    exe = os.readlink(p / "exe")
                    # Another test's game may have the same name.
                    if os.path.basename(exe) in names and exe.startswith(str(self.base)):
                        found[p.name] = (p / "attr/current").read_text().strip("\0\n")
                except OSError:
                    continue
            return found
        proc = subprocess.Popen([str(repo_path("sandbox-game")), "--headless", "--net",
                                 "--require=pasta-domain", "--name", "domain-game", self.game, "sleep", "60"],
                                env=self.env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.kill)
        for _ in range(100):
            # Kept: pasta goes on in a process of its own, and a second look
            # could fall in between.
            if (found := domains()) or proc.poll() is not None:
                break
            time.sleep(0.1)
        self.assertTrue(found, proc.stderr.read() if proc.poll() is not None else "no pasta")
        for pid, context in found.items():
            self.assertEqual(context.split(":")[2], "sandbox_pasta_t", (pid, context))
        for copy in (self.runtime / "sandbox-game").glob("domain-game-pasta*"):
            if not copy.name.endswith(".new") and ".pid." not in copy.name:
                self.assertIn(":sandbox_pasta_exec_t:",
                              os.getxattr(copy, "security.selinux").decode(), copy)
        self.cli("--stop", "domain-game")
        proc.wait(timeout=10)

    def test_selinux_policy_module_builds(self):
        checkmodule = shutil.which("checkmodule")
        if not checkmodule:
            self.skipTest("checkmodule (package checkpolicy) is not installed")
        out = self.base / "sandbox_pasta.mod"
        result = subprocess.run([checkmodule, "-M", "-m", "-o", str(out),
                                 str(ROOT / "selinux" / "sandbox_pasta.te")],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_network_lets_nothing_in(self):
        # No port of this machine leads into the sandbox: pasta forwards none.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        import socket
        import time
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--net", self.game, "python3", "-c",
             "import socket, sys\n"
             "for family, host in ((socket.AF_INET, '0.0.0.0'), (socket.AF_INET6, '::')):\n"
             "    try:\n"
             "        s = socket.socket(family); s.bind((host, %d)); s.listen()\n"
             "    except OSError:\n"
             "        continue\n"
             "    globals()[host] = s\n"
             "print('ready', flush=True); sys.stdin.read()" % port],
            env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "ready",
                         proc.stderr.read() if proc.poll() is not None else "")
        own = [a["local"] for link in json.loads(subprocess.run(
                   [shutil.which("ip") or "/usr/sbin/ip", "-j", "addr", "show"],
                   capture_output=True, text=True, check=True).stdout)
               for a in link.get("addr_info", [])]
        for address in own:
            with self.subTest(address=address), socket.socket(
                    socket.AF_INET6 if ":" in address else socket.AF_INET) as client:
                client.settimeout(2)
                if address.startswith("fe80:"):
                    continue
                self.assertNotEqual(client.connect_ex((address, port)), 0,
                                    f"reached the game at {address}:{port}")
        proc.stdin.close()
        proc.wait(timeout=10)

    def test_stop_ends_only_the_named_sandbox_and_counts_as_clean(self):
        # "game" and "game-2": a prefix match would take the wrong one down.
        def launch(name):
            # A command-line search also matched sandbox-uid while it was
            # still setting up the namespace. Wait for the payload itself.
            return self.launch_named(name, '/bin/sh', '-c', 'echo ready; exec sleep 60')
        first = launch("game")
        second = launch("game-2")

        missing = self.cli("--stop", "no-such-game", check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("no running sandbox named 'no-such-game'", missing.stderr)
        # An empty name is a mistake, not --stop-all: nothing may be stopped.
        empty = self.cli("--stop=", check=False)
        self.assertNotEqual(empty.returncode, 0)
        self.assertEqual(empty.stdout, "")

        self.assertEqual(self.cli("--stop", "game").stdout.strip(), "stopped game")
        first.wait(timeout=10)
        self.assertEqual(first.returncode, 0, first.stderr.read())
        self.assertFalse((self.home / "game-sandboxes" / "game" / ".stopped").exists())
        self.assertIsNone(second.poll(), "stopping 'game' also ended 'game-2'")

        self.assertEqual(self.cli("--stop-all").stdout.strip(), "stopped game-2")
        second.wait(timeout=10)
        self.assertEqual(second.returncode, 0)

    def test_stop_kills_only_sandboxes_still_running(self):
        # Stand-ins for outer bwraps. "stuck" ignores TERM, so after the wait
        # --stop has to kill it. "reused" goes on TERM and its PID becomes
        # some other program: the stand-in turns into one, so that PID is
        # still alive but no longer a sandbox, and must be left alone.
        script = ("import os, signal, sys, time\n"
                  "if sys.argv[1] == 'stuck': signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                  "else: signal.signal(signal.SIGTERM, lambda *_: "
                  "os.execv('/bin/sleep', ['sleep', '60']))\n"
                  "capture, home = sys.argv[3], sys.argv[4]\n"
                  + AttachHelperTests.AS_OUTER_BWRAP +
                  "print(flush=True); time.sleep(60)\n")
        procs = {}
        for name in ("stuck", "reused"):
            home = self.home / "game-sandboxes" / name / "home"
            home.mkdir(parents=True)
            procs[name] = subprocess.Popen(
                ["/bin/bash", "-c", 'exec -a bwrap python3 -c "$0" "$1" --bind "$2" "$3"',
                 script, name, str(home), str(self.home)], stdout=subprocess.PIPE, text=True)
            self.addCleanup(procs[name].kill)
            procs[name].stdout.readline()             # signal handling set up
        self.assertEqual(self.cli("--stop-all").stdout.split(), ["stopped", "reused",
                                                                 "stopped", "stuck"])
        self.assertEqual(procs["stuck"].wait(timeout=5), -9)
        self.assertIsNone(procs["reused"].poll(), "a PID no longer a sandbox's was killed")

    def test_launch_from_the_game_folder_imports_nothing_from_it(self):
        # Nautilus runs its scripts in the selected folder, and so may you:
        # cd Game && sandbox-game . -- Python run as "python3 -" or "-c"
        # would look there for json, tempfile and pathlib before the
        # standard library, and run the game's own on the host.
        marker = self.base / "hijacked"
        for module in ("json", "tempfile", "pathlib", "re", "ipaddress", "subprocess"):
            (self.game / f"{module}.py").write_text(
                f"open({str(marker)!r}, 'a').write({module!r} + '\\n')\n")
        self.cli("--headless", "--name", "cwd", ".", "/bin/true", cwd=self.game)
        self.assertFalse(marker.exists(), marker.read_text() if marker.exists() else "")

    def test_reset_install_splits_no_save_name_and_follows_no_link(self):
        secret = self.base / "host-folder"
        secret.mkdir()
        (secret / "id").write_text("host secret\n")
        # A folder "a<newline>x" holding "id<newline>save": read line by
        # line, the saves would be a, x/id and save -- and x a link of the
        # game's to that host folder, so its id would move into overlay/rw/.
        self.run_guest(f"ln -s {secret} /game/x; nl='\n'; mkdir \"/game/a${{nl}}x\"; "
                       "echo odd > \"/game/a${nl}x/id${nl}save\"; touch /game/a /game/save; "
                       "echo changed > /game/other", "--name", "odd")
        capture = self.home / "game-sandboxes" / "odd"
        result = self.cli("--reset-install", "odd", check=False)
        self.assertTrue((secret / "id").is_file(), "a host file was moved into the sandbox")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "overlay/rw" / "x").exists())
        self.assertEqual((capture / "overlay/rw" / "a\nx" / "id\nsave").read_text(), "odd\n")
        self.assertTrue((capture / "overlay/rw" / "save").is_file())
        self.assertFalse((capture / "overlay/rw" / "other").exists())
        self.assertIn("kept: $'a\\nx/id\\nsave'", result.stdout)

    def test_reset_install_moves_an_old_capture_to_the_new_layout(self):
        capture = self.home / "game-sandboxes" / "old-layout"
        for d in ("rw", "work", "home"):
            (capture / d).mkdir(parents=True)
        (capture / "rw" / "save").write_text("save")
        (capture / "rw" / "changed").write_text("changed")
        result = self.cli("--reset-install", "old-layout")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "rw").exists())
        self.assertFalse((capture / "work").exists())
        self.assertEqual((capture / "overlay/rw/save").read_text(), "save")
        self.assertFalse((capture / "overlay/rw/changed").exists())
        self.assertTrue((capture / "overlay/work").is_dir())

    def test_reset_install_moves_nothing_through_a_link(self):
        # find follows no link, and the game is stopped while this runs; a
        # folder above a save turning into one is refused all the same.
        self.run_guest("mkdir -p /game/sub/saves; echo s > /game/sub/saves/1", "--name", "linked")
        capture = self.home / "game-sandboxes" / "linked"
        lib = repo_path("sandbox-game")
        script = self.base / "reset-with-link.sh"
        # Swap the folder for a link between the look and the move, which
        # find cannot see: the check before moving must.
        secret = self.base / "host-folder"
        (secret / "saves").mkdir(parents=True)
        (secret / "saves" / "1").write_text("host secret\n")
        script.write_text(
            f"source <(sed -n '/^reset_install() {{/,/^}}/p' {lib})\n"
            "stopped_sandbox() { :; }; reclaim() { :; }; confirm() { :; };\n"
            "unlock_work() { :; }; unlock_dirs() { :; };\n"
            "relocate_layers() { :; }\n"
            f"SANDBOXES={capture.parent}\n"
            "find() { command find \"$@\"; local r=$?\n"
            f"  [ -L {capture}/overlay/rw/sub ] || {{ rm -rf {capture}/overlay/rw/sub; ln -s {secret} {capture}/overlay/rw/sub; }}\n"
            "  return $r; }\n"
            "reset_install linked\n")
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("is not a folder; not resetting", result.stderr)
        self.assertEqual((secret / "saves" / "1").read_text(), "host secret\n")

    def test_remove_prefix_removes_proton_state_and_keeps_shared_files(self):
        capture = self.home / "game-sandboxes" / "native-game"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        for path in (roaming / "Godot/1.0", roaming / "RenPy/saves",
                     capture / "home", capture / "overlay/rw", capture / "icons",
                     capture / "steam/legacycompat", capture / "registry-backup",
                     capture / "proton/rw"):
            path.mkdir(parents=True)
        (roaming / "Godot/1.0/save.dat").write_text("godot save\n")
        (roaming / "RenPy/saves/1.save").write_text("renpy save\n")
        (capture / "compat/pfx/system.reg").write_text("WINE REGISTRY Version 2\n")
        (capture / "tray-hidden").write_text("")
        (capture / "home/save").write_text("home save\n")
        (capture / "overlay/rw/change").write_text("changed\n")
        (capture / "mac-address").write_text("00:11:22:33:44:55\n")
        (capture / "lastrun.log").write_text("log\n")
        (capture / "manager.json").write_text("{}\n")
        (capture / "source.json").write_text("{}\n")
        (capture / "icons/icon.png").write_text("icon\n")

        result = self.cli("--remove-prefix", "native-game")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((capture / "home/.local/share/godot/1.0/save.dat").read_text(),
                         "godot save\n")
        self.assertEqual((capture / "home/.renpy/saves/1.save").read_text(), "renpy save\n")
        for gone in ("compat", "steam", "registry-backup", "tray-hidden", "proton"):
            self.assertFalse((capture / gone).exists(), gone)
        for kept in ("home/save", "overlay/rw/change", "mac-address", "lastrun.log",
                     "manager.json", "source.json", "icons/icon.png"):
            self.assertTrue((capture / kept).exists(), kept)
        # Nothing else was in the prefix's user folders, so nothing is kept.
        self.assertFalse((capture / "prefix-userdata").exists())
        self.assertNotIn("kept", result.stdout)
        self.assertIn("moved Godot saves to home/.local/share/godot", result.stdout)
        self.assertIn("moved Ren'Py saves to home/.renpy", result.stdout)
        self.assertIn("removed the Windows prefix of native-game; a later Proton launch "
                      "makes a new one", result.stdout)

    def test_remove_prefix_moves_saves_into_empty_destinations(self):
        capture = self.home / "game-sandboxes" / "empty-dest"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot").mkdir(parents=True)
        (roaming / "RenPy").mkdir(parents=True)
        (roaming / "Godot/save.dat").write_text("godot save\n")
        (roaming / "RenPy/1.save").write_text("renpy save\n")
        (capture / "home/.local/share/godot").mkdir(parents=True)
        (capture / "home/.renpy").mkdir(parents=True)

        result = self.cli("--remove-prefix", "empty-dest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((capture / "home/.local/share/godot/save.dat").read_text(),
                         "godot save\n")
        self.assertEqual((capture / "home/.renpy/1.save").read_text(), "renpy save\n")
        self.assertFalse((capture / "compat").exists())
        self.assertFalse((capture / "home/.local/share/godot/godot").exists())
        self.assertFalse((capture / "home/.renpy/RenPy").exists())

    def test_remove_prefix_refuses_when_a_destination_has_data(self):
        capture = self.home / "game-sandboxes" / "both-hold-data"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot").mkdir(parents=True)
        (roaming / "RenPy").mkdir(parents=True)
        (roaming / "Godot/save.dat").write_text("godot save\n")
        (roaming / "RenPy/1.save").write_text("renpy save\n")
        godot_dest = capture / "home/.local/share/godot"
        renpy_dest = capture / "home/.renpy"
        godot_dest.mkdir(parents=True)
        renpy_dest.mkdir(parents=True)
        (renpy_dest / "existing").write_text("native save\n")
        (capture / "steam").mkdir()
        (capture / "tray-hidden").write_text("")

        result = self.cli("--remove-prefix", "both-hold-data", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing was moved or removed", result.stderr)
        self.assertIn(str(roaming / "RenPy"), result.stderr)
        self.assertIn(str(renpy_dest), result.stderr)
        # The conflict was found before the other pair moved anything.
        self.assertTrue((roaming / "Godot/save.dat").is_file())
        self.assertFalse((godot_dest / "save.dat").exists())
        self.assertEqual((renpy_dest / "existing").read_text(), "native save\n")
        self.assertTrue((capture / "compat").is_dir())
        self.assertTrue((capture / "steam").is_dir())
        self.assertTrue((capture / "tray-hidden").exists())

    def test_remove_prefix_never_follows_a_symlinked_save_folder(self):
        outside = self.base / "outside-godot"
        outside.mkdir()
        (outside / "save.dat").write_text("outside save\n")
        capture = self.home / "game-sandboxes" / "linked-saves"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        roaming.mkdir(parents=True)
        (roaming / "Godot").symlink_to(outside, target_is_directory=True)
        (capture / "home").mkdir()

        result = self.cli("--remove-prefix", "linked-saves")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((outside / "save.dat").is_file())
        self.assertEqual((outside / "save.dat").read_text(), "outside save\n")
        self.assertFalse((capture / "home/.local/share/godot").exists())
        self.assertFalse((capture / "compat").exists())
        self.assertNotIn("moved Godot saves", result.stdout)

    def test_remove_prefix_refuses_a_symlinked_compat(self):
        outside = self.base / "outside-prefix"
        (outside / "pfx/drive_c").mkdir(parents=True)
        (outside / "pfx/drive_c/save").write_text("outside save\n")
        capture = self.home / "game-sandboxes" / "linked-compat"
        (capture / "home").mkdir(parents=True)
        (capture / "steam").mkdir()
        (capture / "compat").symlink_to(outside, target_is_directory=True)

        result = self.cli("--remove-prefix", "linked-compat", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("linked-compat has no Windows prefix", result.stderr)
        self.assertTrue((capture / "compat").is_symlink())
        self.assertTrue((outside / "pfx/drive_c/save").is_file())
        self.assertTrue((capture / "steam").is_dir())

    def test_remove_prefix_needs_a_prefix(self):
        capture = self.home / "game-sandboxes" / "no-prefix"
        (capture / "home").mkdir(parents=True)

        result = self.cli("--remove-prefix", "no-prefix", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("no-prefix has no Windows prefix", result.stderr)
        self.assertTrue((capture / "home").is_dir())

    def test_remove_prefix_moves_a_godot_user_folder_of_its_own(self):
        # The game's pack says where it keeps user://: a folder of its own
        # right in AppData/Roaming, not below Godot/. The manager's record of
        # the game folder comes first; when that is gone, the last launch's.
        game = self.base / "quest"
        game.mkdir()
        self.godot_windows_release("4.2.2", settings=custom_user_dir("Studio\\Quest."), folder=game)
        capture = self.home / "game-sandboxes" / "custom-dir"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Studio/Quest").mkdir(parents=True)
        (roaming / "Studio/Quest/save.dat").write_text("custom save\n")
        (roaming / "Godot/app_userdata/Quest").mkdir(parents=True)
        (roaming / "Godot/app_userdata/Quest/settings.cfg").write_text("settings\n")
        (capture / "manager.json").write_text(json.dumps({"directory": str(self.base / "gone")}))
        (capture / "source.json").write_text(json.dumps({"directory": str(game)}))

        result = self.cli("--remove-prefix", "custom-dir")
        self.assertEqual(result.returncode, 0, result.stderr)
        # Where the native 4.2 runtime looks: Linux keeps the trailing period.
        self.assertEqual((capture / "home/.local/share/Studio/Quest./save.dat").read_text(),
                         "custom save\n")
        self.assertEqual(
            (capture / "home/.local/share/godot/app_userdata/Quest/settings.cfg").read_text(),
            "settings\n")
        self.assertIn("moved Godot saves from AppData/Roaming/Studio/Quest to "
                      "home/.local/share/Studio/Quest.", result.stdout)
        self.assertFalse((capture / "compat").exists())
        # The empty Studio folder left behind holds nothing worth keeping.
        self.assertFalse((capture / "prefix-userdata").exists())

    def prefix_with_custom_dir(self, name, folder, files):
        """A sandbox NAME whose Godot game keeps user:// in FOLDER of its own,
        with FILES ({path below AppData/Roaming or home/: text}) in place."""
        game = self.base / f"game-{name}"
        game.mkdir()
        self.godot_windows_release("4.2.2", settings=custom_user_dir(folder), folder=game)
        capture = self.home / "game-sandboxes" / name
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        roaming.mkdir(parents=True)
        for path, text in files.items():
            target = capture / path if path.startswith("home/") else roaming / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        (capture / "source.json").write_text(json.dumps({"directory": str(game)}))
        return capture, roaming

    def test_remove_prefix_custom_folders_overlapping_godots_and_renpys(self):
        # The custom folder may be Godot's or Ren'Py's own, or inside them:
        # each save still ends up where the native game looks, in one go.
        share = ".local/share"
        cases = {
            # inside the folder Godot's saves go to: that one moves first
            "godot/MyGame": ({"godot/MyGame/s": "custom", "Godot/app_userdata/X/c": "other"},
                             {f"{share}/godot/MyGame/s": "custom",
                              f"{share}/godot/app_userdata/X/c": "other"}),
            # Godot's own folder: it moves where the game looks, once
            "Godot": ({"Godot/s": "custom"}, {f"{share}/Godot/s": "custom"}),
            "RenPy": ({"RenPy/s": "custom"}, {f"{share}/RenPy/s": "custom"}),
            # inside Roaming/Godot, with native saves already in home: what
            # is left of Roaming/Godot is nothing, and so no conflict
            "Godot/MyGame": ({"Godot/MyGame/s": "custom", "home/.local/share/godot/n": "native"},
                             {f"{share}/Godot/MyGame/s": "custom", f"{share}/godot/n": "native"}),
        }
        for index, (folder, (files, expected)) in enumerate(cases.items()):
            with self.subTest(folder=folder):
                capture, _ = self.prefix_with_custom_dir(f"overlap{index}", folder, files)
                result = self.cli("--remove-prefix", f"overlap{index}", check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                for path, text in expected.items():
                    self.assertEqual((capture / "home" / path).read_text(), text)
                self.assertFalse((capture / "compat").exists())
                self.assertFalse((capture / "prefix-userdata").exists())

    def test_remove_prefix_checks_every_destination_before_moving(self):
        # A link, an unreadable folder, or two saves for one place, at any
        # destination: refused before the first save moves.
        files = {"Studio/Quest/s": "custom", "RenPy/r": "renpy", "Godot/g": "godot"}
        capture, roaming = self.prefix_with_custom_dir("link", "Studio\\Quest", files)
        (capture / "home").mkdir()
        (capture / "home" / ".renpy").symlink_to(self.base)
        result = self.cli("--remove-prefix", "link", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("symbolic link", result.stderr)
        self.assertIn("nothing was moved or removed", result.stderr)
        self.assertEqual((roaming / "Studio/Quest/s").read_text(), "custom")
        self.assertFalse((capture / "home/.local/share/Studio").exists())

        files = {"Studio/Quest/s": "custom", "Godot/g": "godot",
                 "home/.local/share/godot/n": "native"}
        capture, roaming = self.prefix_with_custom_dir("closed", "Studio\\Quest", files)
        closed = capture / "home/.local/share/godot"
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o755)
        result = self.cli("--remove-prefix", "closed", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual((roaming / "Studio/Quest/s").read_text(), "custom")
        self.assertTrue((roaming / "Godot/g").exists())
        closed.chmod(0o755)

    def test_remove_prefix_follows_no_link_in_a_folder_moved_before(self):
        # The custom folder lands inside Godot's, which moves first: the way
        # there is then what the game left in AppData/Roaming/Godot, and a
        # link there would take the second move anywhere on the host.
        outside = self.base / "outside"
        outside.mkdir()
        files = {"Godot/g": "godot", "godot/Sub/MyGame/s": "custom"}
        capture, roaming = self.prefix_with_custom_dir("sublink", "godot/Sub/MyGame", files)
        (roaming / "Godot/Sub").symlink_to(outside)
        result = self.cli("--remove-prefix", "sublink", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing was moved or removed", result.stderr)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual((roaming / "godot/Sub/MyGame/s").read_text(), "custom")
        self.assertEqual((roaming / "Godot/g").read_text(), "godot")
        self.assertFalse((capture / "home/.local/share/godot").exists())
        # A file there blocks the way just as well; found before anything moves.
        files = {"Godot/g": "godot", "Godot/Sub": "file", "godot/Sub/MyGame/s": "custom"}
        capture, roaming = self.prefix_with_custom_dir("subfile", "godot/Sub/MyGame", files)
        result = self.cli("--remove-prefix", "subfile", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing was moved or removed", result.stderr)
        self.assertEqual((roaming / "Godot/g").read_text(), "godot")
        self.assertFalse((capture / "home/.local/share/godot").exists())

    def test_remove_prefix_checks_it_can_write_every_destination_first(self):
        # Godot's saves could move (.local/share can be written to), Ren'Py's
        # not (home/ cannot): neither does.
        files = {"Godot/g": "godot", "RenPy/r": "renpy", "home/.local/share/keep": "x"}
        capture, roaming = self.prefix_with_custom_dir("readonly", "Studio\\Quest", files)
        (capture / "home").chmod(0o500)
        self.addCleanup((capture / "home").chmod, 0o755)
        result = self.cli("--remove-prefix", "readonly", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot be written to", result.stderr)
        self.assertEqual((roaming / "Godot/g").read_text(), "godot")
        self.assertFalse((capture / "home/.local/share/godot").exists())

    def test_remove_prefix_moves_a_custom_folder_inside_godots_where_linux_keeps_it(self):
        # A feature override names another folder for Linux than for Windows,
        # both in Godot's: the Windows one moves along with Godot's folder,
        # then on to where the native game looks.
        game = self.base / "game-renamed"
        game.mkdir()
        settings = custom_user_dir("godot/Other") + [
            ("application/config/custom_user_dir_name.windows", "Godot/MyGame")]
        self.godot_windows_release("4.2.2", settings=settings, folder=game)
        capture = self.home / "game-sandboxes" / "renamed"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot/MyGame").mkdir(parents=True)
        (roaming / "Godot/MyGame/s").write_text("custom")
        (roaming / "Godot/g").write_text("godot")
        (capture / "source.json").write_text(json.dumps({"directory": str(game)}))
        result = self.cli("--remove-prefix", "renamed", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        share = capture / "home/.local/share"
        self.assertEqual((share / "godot/Other/s").read_text(), "custom")
        self.assertEqual((share / "godot/g").read_text(), "godot")
        self.assertFalse((share / "godot/MyGame").exists())
        self.assertFalse((capture / "compat").exists())
        # Into itself, it cannot go: refused, nothing moved.
        game = self.base / "game-inside"
        game.mkdir()
        settings = custom_user_dir("godot/MyGame/Sub") + [
            ("application/config/custom_user_dir_name.windows", "Godot/MyGame")]
        self.godot_windows_release("4.2.2", settings=settings, folder=game)
        capture = self.home / "game-sandboxes" / "inside"
        roaming = capture / "compat/pfx/drive_c/users/steamuser/AppData/Roaming"
        (roaming / "Godot/MyGame").mkdir(parents=True)
        (roaming / "Godot/MyGame/s").write_text("custom")
        (capture / "source.json").write_text(json.dumps({"directory": str(game)}))
        result = self.cli("--remove-prefix", "inside", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("nothing was moved or removed", result.stderr)
        self.assertEqual((roaming / "Godot/MyGame/s").read_text(), "custom")

    def test_remove_prefix_opens_a_closed_compat_folder_first(self):
        files = {"Godot/g": "godot"}
        capture, roaming = self.prefix_with_custom_dir("closedcompat", "Studio\\Quest", files)
        (capture / "compat").chmod(0)
        self.addCleanup(lambda: (capture / "compat").exists() and (capture / "compat").chmod(0o755))
        result = self.cli("--remove-prefix", "closedcompat", check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("has no Windows prefix", result.stderr)
        self.assertEqual((capture / "home/.local/share/godot/g").read_text(), "godot")
        self.assertFalse((capture / "compat").exists())

    def test_remove_prefix_keeps_user_data_it_does_not_know(self):
        # No game folder recorded, so nothing says where this Godot game's
        # own user folder is -- nor anyone else's. A fresh Proton prefix has
        # no files in users/ or ProgramData/, so whatever is there now was
        # put there, and is kept.
        capture = self.home / "game-sandboxes" / "unknown-data"
        drive = capture / "compat/pfx/drive_c"
        user = drive / "users/steamuser"
        keep = {
            "users/steamuser/AppData/Roaming/Studio/Quest/save.dat": "users/steamuser/AppData/Roaming/Studio",
            "users/steamuser/AppData/Local/Other/settings.ini": "users/steamuser/AppData/Local/Other",
            "users/steamuser/AppData/LocalLow/Dev/Game/data": "users/steamuser/AppData/LocalLow/Dev",
            "users/steamuser/Documents/My Games/Game/save": "users/steamuser/Documents/My Games",
            "users/steamuser/Saved Games/Game/save": "users/steamuser/Saved Games/Game",
            "users/steamuser/AppData/Local/Temporary Game/save": "users/steamuser/AppData/Local/Temporary Game",
            "users/Public/Documents/shared": "users/Public/Documents/shared",
            "ProgramData/Vendor/Game/save": "ProgramData/Vendor",
            "saves/slot1": "saves",
            "top.txt": "top.txt",
        }
        gone = ["users/steamuser/AppData/Local/Temp/tmp1", "users/steamuser/Temp/tmp2",
                "users/steamuser/AppData/Local/D3DSCache/cache",
                "users/steamuser/AppData/Local/Microsoft/Windows/INetCache/page",
                "windows/system32/kernel32.dll", "Program Files/Common Files/file",
                # Proton's own, written on every launch.
                "openxr/wineopenxr64.json", "vrclient/bin/vrclient_x64.dll"]
        for relative in [*keep, *gone]:
            (drive / relative).parent.mkdir(parents=True, exist_ok=True)
            (drive / relative).write_text(relative + "\n")
        # Wine's own links, and an empty folder, are not data.
        (user / "Application Data").symlink_to("AppData/Roaming")
        (user / "Music").mkdir()

        result = self.cli("--remove-prefix", "unknown-data")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "compat").exists())
        kept = capture / "prefix-userdata"
        for relative in keep:
            self.assertEqual((kept / relative).read_text(), relative + "\n", relative)
        for system in ("windows", "Program Files", "openxr", "vrclient"):
            self.assertFalse((kept / system).exists(), system)
        self.assertIn(f"kept other files games left in the prefix, laid out as on C:, in {kept}:",
                      result.stdout)
        listed = [line.strip() for line in result.stdout.splitlines() if line.startswith("  ")]
        self.assertEqual(sorted(listed, key=str.casefold),
                         sorted(set(keep.values()), key=str.casefold))
        self.assertIn("removed the Windows prefix of unknown-data", result.stdout)

        # A later prefix's leftovers never go into the earlier ones.
        (user / "Documents").mkdir(parents=True)
        (user / "Documents/again.txt").write_text("again\n")
        result = self.cli("--remove-prefix", "unknown-data")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((capture / "prefix-userdata-2/users/steamuser/Documents/again.txt")
                         .read_text(), "again\n")
        self.assertEqual((kept / "top.txt").read_text(), "top.txt\n")

    def test_remove_prefix_removes_an_empty_kept_folder_when_no_move_succeeds(self):
        capture = self.home / "game-sandboxes" / "failed-move"
        drive = capture / "compat/pfx/drive_c"
        (drive / "users/steamuser/Documents").mkdir(parents=True)
        (drive / "users/steamuser/Documents/save.dat").write_text("save\n")
        # A default ACL without write makes the newly made kept folder refuse
        # the move, as an unwritable target would.
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, 5, 0xFFFFFFFF)
            for tag in (0x01, 0x04, 0x10, 0x20))    # user, group, mask, other: r-x
        try:
            os.setxattr(capture, "system.posix_acl_default", acl)
        except OSError as error:
            self.skipTest(f"default ACLs are not available: {error}")
        self.addCleanup(os.removexattr, capture, "system.posix_acl_default")

        result = self.cli("--remove-prefix", "failed-move", check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("the prefix was left alone", result.stderr)
        self.assertEqual(list(capture.glob("prefix-userdata*")), [])
        self.assertTrue((drive / "users/steamuser/Documents/save.dat").is_file())

    def test_remove_prefix_keeps_nothing_for_caches_and_links(self):
        outside = self.base / "outside-documents"
        outside.mkdir()
        (outside / "host.txt").write_text("host file\n")
        capture = self.home / "game-sandboxes" / "caches-only"
        user = capture / "compat/pfx/drive_c/users/steamuser"
        (user / "AppData/Local/Temp").mkdir(parents=True)
        (user / "AppData/Local/Temp/tmp").write_text("temporary\n")
        (user / "Documents").symlink_to(outside, target_is_directory=True)

        result = self.cli("--remove-prefix", "caches-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "compat").exists())
        self.assertFalse((capture / "prefix-userdata").exists())
        self.assertEqual((outside / "host.txt").read_text(), "host file\n")

    def test_remove_prefix_keeps_a_registry_games_keep_settings_in(self):
        stock = ('WINE REGISTRY Version 2\n;; All keys relative to \\User\n\n'
                 '#arch=win64\n\n'
                 '[Software\\\\Microsoft\\\\Windows\\\\CurrentVersion\\\\Explorer] 1700000000\n'
                 '#time=1da\n"x"=dword:00000001\n\n'
                 '[Software\\\\Valve\\\\Steam] 1700000000\n\n'
                 '[Software\\\\Wine\\\\Explorer] 1700000000\n"ShowSystray"=dword:00000000\n\n'
                 '[Software\\\\Wow6432Node\\\\Microsoft\\\\Direct3D] 1700000000\n\n'
                 '[Control Panel\\\\Desktop] 1700000000\n')

        def prefix(name, user_reg, backup=None):
            capture = self.home / "game-sandboxes" / name
            (capture / "compat/pfx/drive_c/users/steamuser").mkdir(parents=True)
            (capture / "compat/pfx/user.reg").write_text(user_reg)
            if backup is not None:
                (capture / "registry-backup").mkdir()
                (capture / "registry-backup/user.reg").write_text(backup)
            return capture

        # Wine's, Microsoft's and Proton's own keys only: nothing to keep.
        capture = prefix("stock-registry", stock)
        result = self.cli("--remove-prefix", "stock-registry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "compat").exists())
        self.assertFalse((capture / "prefix-userdata").exists())
        self.assertNotIn("kept", result.stdout)
        # A game's own, as Unity's PlayerPrefs are, 64- or 32-bit.
        game = (stock + '\n[Software\\\\ExampleStudio\\\\MyGame] 1700000000\n'
                '"unlocked_h1234"=dword:00000001\n\n'
                '[Software\\\\Wow6432Node\\\\Old Vendor\\\\Novel] 1700000000\n"route"="b"\n')
        capture = prefix("game-registry", game)
        result = self.cli("--remove-prefix", "game-registry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "compat").exists())
        self.assertEqual((capture / "prefix-userdata/user.reg").read_text(), game)
        self.assertIn("user.reg, the registry with the games' settings "
                      "(HKCU\\Software\\ExampleStudio, HKCU\\Software\\Old Vendor)", result.stdout)
        # One emptied by a crash: its last good copy is what is kept.
        capture = prefix("damaged-registry", "", backup=game)
        result = self.cli("--remove-prefix", "damaged-registry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((capture / "prefix-userdata/user.reg").read_text(), game)
        self.assertFalse((capture / "registry-backup").exists())
        # A link is not followed: the file it names stays where it is.
        outside = self.base / "outside.reg"
        outside.write_text(game)
        capture = prefix("linked-registry", stock)
        (capture / "compat/pfx/user.reg").unlink()
        (capture / "compat/pfx/user.reg").symlink_to(outside)
        result = self.cli("--remove-prefix", "linked-registry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((capture / "prefix-userdata").exists())
        self.assertEqual(outside.read_text(), game)

    def test_remove_prefix_keeps_the_registry_without_a_drive_c(self):
        # A prefix whose drive_c is gone or a link still has its registry:
        # the game's PlayerPrefs are there to keep, not delete.
        game = ('WINE REGISTRY Version 2\n[Software\\\\ExampleStudio\\\\MyGame] -1\n'
                '"unlocked"=dword:00000001\n')
        for label, make in (("missing", None), ("link", "link")):
            with self.subTest(label):
                capture = self.home / "game-sandboxes" / f"no-drive-{label}"
                (capture / "compat/pfx").mkdir(parents=True)
                (capture / "compat/pfx/user.reg").write_text(game)
                (capture / "home").mkdir()
                outside = self.base / f"outside-drive-{label}"
                outside.mkdir()
                (outside / "host-file").write_text("host\n")
                if make:
                    (capture / "compat/pfx/drive_c").symlink_to(
                        outside, target_is_directory=True)
                result = self.cli("--remove-prefix", f"no-drive-{label}")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse((capture / "compat").exists())
                self.assertEqual((capture / "prefix-userdata/user.reg").read_text(), game)
                self.assertEqual((outside / "host-file").read_text(), "host\n")

    def test_remove_prefix_gives_the_registry_a_name_of_its_own(self):
        # drive_c/user.reg is the game's own file; the prefix's registry goes
        # beside it under another name, whether that entry is a file or a dir.
        game = ('WINE REGISTRY Version 2\n[Software\\\\ExampleStudio\\\\MyGame] 1\n'
                '"unlocked"=dword:00000001\n')
        for label, kind in (("file", "file"), ("folder", "dir")):
            with self.subTest(label):
                capture = self.home / "game-sandboxes" / f"collision-{label}"
                drive = capture / "compat/pfx/drive_c"
                drive.mkdir(parents=True)
                if kind == "file":
                    (drive / "user.reg").write_text("the game's own file\n")
                else:
                    (drive / "user.reg").mkdir()
                    (drive / "user.reg/inside").write_text("inside\n")
                (capture / "compat/pfx/user.reg").write_text(game)
                result = self.cli("--remove-prefix", f"collision-{label}")
                self.assertEqual(result.returncode, 0, result.stderr)
                kept = capture / "prefix-userdata"
                if kind == "file":
                    self.assertEqual((kept / "user.reg").read_text(),
                                     "the game's own file\n")
                else:
                    self.assertEqual((kept / "user.reg/inside").read_text(), "inside\n")
                self.assertEqual((kept / "pfx-user.reg").read_text(), game)
                self.assertIn("pfx-user.reg, the registry with the games' settings "
                              "(HKCU\\Software\\ExampleStudio)", result.stdout)
                self.assertFalse((capture / "compat").exists())

    def test_remove_prefix_keeps_a_registry_with_negative_timestamps(self):
        # Wine can write -1 for a key it has no time for; that is still a key.
        registry = ('WINE REGISTRY Version 2\n[Software\\\\Old Studio\\\\Novel] -1\n'
                    '"route"="b"\n')
        capture = self.home / "game-sandboxes" / "negative-registry"
        (capture / "compat/pfx").mkdir(parents=True)
        (capture / "compat/pfx/user.reg").write_text(registry)
        (capture / "home").mkdir()
        result = self.cli("--remove-prefix", "negative-registry")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((capture / "prefix-userdata/user.reg").read_text(), registry)
        # An empty vendor names nothing to keep.
        empty = self.home / "game-sandboxes" / "empty-vendor"
        (empty / "compat/pfx").mkdir(parents=True)
        (empty / "compat/pfx/user.reg").write_text(
            "WINE REGISTRY Version 2\n[Software\\\\] 1700000000\n")
        result = self.cli("--remove-prefix", "empty-vendor")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((empty / "prefix-userdata").exists())

    def test_remove_prefix_keeps_a_registry_too_large_to_read(self):
        # Past the parse cap it is kept whole rather than read or dropped.
        capture = self.home / "game-sandboxes" / "large-registry"
        (capture / "compat/pfx").mkdir(parents=True)
        registry = capture / "compat/pfx/user.reg"
        with open(registry, "wb") as out:
            out.write(b"WINE REGISTRY Version 2\n[Software\\\\Microsoft\\\\Windows] 1\n")
            out.truncate((64 << 20) + 1)
        (capture / "home").mkdir()
        result = self.cli("--remove-prefix", "large-registry")
        self.assertEqual(result.returncode, 0, result.stderr)
        kept = capture / "prefix-userdata/user.reg"
        self.assertEqual(kept.stat().st_size, (64 << 20) + 1)
        self.assertIn("kept whole", result.stdout)
        self.assertFalse((capture / "compat").exists())

    def test_remove_prefix_refuses_a_running_sandbox(self):
        capture = self.home / "game-sandboxes" / "busy-prefix"
        (capture / "home").mkdir(parents=True)
        (capture / "compat/pfx").mkdir(parents=True)
        script = ("import os, signal, sys, time\n"
                  "capture, home = sys.argv[3], sys.argv[4]\n"
                  + AttachHelperTests.AS_OUTER_BWRAP +
                  "print(flush=True); time.sleep(60)\n")
        proc = subprocess.Popen(
            ["/bin/bash", "-c", 'exec -a bwrap python3 -c "$0" "$1" --bind "$2" "$3"',
             script, "busy-prefix", str(capture / "home"), str(self.home)],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        proc.stdout.readline()             # the outer bwrap command line is there
        proc.stdout.close()

        result = self.cli("--remove-prefix", "busy-prefix", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("is running", result.stderr)
        self.assertTrue((capture / "compat/pfx").is_dir())

    def test_list_reset_install_and_delete(self):
        (self.game / "www").mkdir()
        (self.game / "www" / "data.js").write_text("original\n")
        (self.game / "www" / "old.js").write_text("original\n")
        # Saves as three engines keep them in the install: RPG Maker MV/MZ,
        # Ren'Py, and RPG Maker XP/VX/VX Ace (a file, not a folder).
        # And one nested deep, where no depth limit may lose it.
        self.run_guest("mkdir -p /game/www/save /game/game/saves /game/a/b/c/d/e/saves; "
                       "echo s > /game/www/save/file1.rpgsave; "
                       "echo r > /game/game/saves/1-1-LT1.save; echo x > /game/Save01.rxdata; "
                       "echo d > /game/a/b/c/d/e/saves/slot.dat; "
                       "echo changed > /game/www/data.js; rm /game/www/old.js; "
                       'echo cfg > "$HOME/config"; sleep 1', "--name", "managed")
        capture = self.home / "game-sandboxes" / "managed"

        listing = self.cli("--list").stdout
        self.assertRegex(listing, r"(?m)^managed\s+\S+\s+(<1m|\dm)\s+\d{4}-\d\d-\d\d ")

        result = self.cli("--reset-install", "managed")
        for kept in ("www/save", "game/saves", "Save01.rxdata", "a/b/c/d/e/saves"):
            self.assertIn(f"kept: {kept}", result.stdout)
        seen = self.run_guest("cat /game/www/data.js /game/www/old.js /game/www/save/file1.rpgsave "
                              "/game/game/saves/1-1-LT1.save /game/Save01.rxdata "
                              "/game/a/b/c/d/e/saves/slot.dat",
                              "--name", "managed").stdout.split()
        self.assertEqual(seen, ["original", "original", "s", "r", "x", "d"])  # saves kept, the rest undone
        self.assertEqual((capture / "home" / "config").read_text(), "cfg\n")
        self.assertIn("nothing changed", self.cli("--reset-install", "managed").stdout)
        # A directory the game made and left empty is a change too.
        (capture / "overlay/rw" / "created-dir").mkdir()
        self.assertIn("created-dir", self.cli("--reset-install", "managed").stdout)
        self.assertFalse((capture / "overlay/rw" / "created-dir").exists())

        # Never while it runs, and only ever a name under ~/game-sandboxes.
        import time
        proc = subprocess.Popen([str(repo_path("sandbox-game")), "--headless", "--name", "managed",
                                 self.game, "sleep", "60"], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        for _ in range(100):
            if "running" in self.cli("--list").stdout:
                break
            time.sleep(0.1)
        refused = self.cli("--delete", "managed", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("is running", refused.stderr)
        self.cli("--stop", "managed")
        proc.wait(timeout=10)
        for bad in ("../home", "no-such-game"):
            self.assertNotEqual(self.cli("--delete", bad, check=False).returncode, 0)
        self.cli("--delete", "managed")
        self.assertFalse(capture.exists())

    def test_help_and_completion_know_every_option(self):
        # Taken from the option parser itself, so neither can fall behind it.
        import re
        script = (repo_path("sandbox-game")).read_text()
        parser = script[script.index('while [ "$#" -gt 0 ]; do'):]
        parser = parser[:parser.index("\ndone\n")]
        options = set(re.findall(r"^\s+(?:-h\|)?(--[a-z0-9-]+)(?:=\*)?\)", parser, re.M))
        self.assertIn("--proton", options)
        help_text = self.cli("--help").stdout
        completion = (ROOT / "completions" / "sandbox-game").read_text()
        for option in sorted(options):
            self.assertIn(option, help_text, f"--help does not mention {option}")
            self.assertRegex(completion, rf"(?<![\w-]){re.escape(option)}(?![\w-])",
                             f"completion does not offer {option}")

    def test_completion_lists_options_and_the_game_folder(self):
        bash_completion = Path("/usr/share/bash-completion/bash_completion")
        if not bash_completion.exists():
            self.skipTest("bash-completion is not installed")
        (self.game / "bin").mkdir()
        (self.game / "bin" / "game.exe").write_text("")
        (self.game / "read me.txt").write_text("")
        def tab(*words):
            script = f"""
                source {bash_completion} 2>/dev/null
                source {ROOT / "completions" / "sandbox-game"}
                COMP_WORDS=(sandbox-game "$@"); COMP_CWORD=$(( ${{#COMP_WORDS[@]}} - 1 ))
                COMP_LINE="${{COMP_WORDS[*]}}"; COMP_POINT=${{#COMP_LINE}}
                _sandbox_game sandbox-game "${{COMP_WORDS[COMP_CWORD]}}" \\
                    "${{COMP_WORDS[COMP_CWORD-1]}}" 2>/dev/null
                printf '%s\\n' "${{COMPREPLY[@]}}"
            """
            return subprocess.run(["bash", "-c", script, "tab", *words], env=self.env,
                                  capture_output=True, text=True).stdout.split("\n")[:-1]
        self.assertEqual(tab("--pro"), ["--proton"])      # plain; = is typed
        self.assertEqual(tab(str(self.game), "/g"), ["/game/"])
        self.assertEqual(sorted(tab(str(self.game), "/game/")),
                         ["/game/bin/", "/game/read me.txt"])
        self.assertEqual(tab(str(self.game), "/game/bin/g"), ["/game/bin/game.exe"])

    def test_completion_treats_names_and_the_game_folder_as_data(self):
        # A name or folder holding a command substitution is completed as
        # written, never expanded while the candidate list is filtered.
        if not shutil.which("bash"):
            self.skipTest("bash is unavailable")
        sandboxes = self.home / "game-sandboxes"
        sandboxes.mkdir(parents=True)
        odd = "$(touch PWNED)"
        (sandboxes / odd).mkdir()
        gamedir = self.base / "$(touch PWNED2)"
        (gamedir / "bin").mkdir(parents=True)
        def complete(*words):
            script = r'''
                _init_completion() {
                    cur=${COMP_WORDS[COMP_CWORD]}
                    prev=${COMP_WORDS[COMP_CWORD-1]}
                    words=("${COMP_WORDS[@]}")
                    cword=$COMP_CWORD
                }
                source "$1"
                shift
                COMP_WORDS=("$@")
                COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 ))
                COMP_LINE="${COMP_WORDS[*]}"; COMP_POINT=${#COMP_LINE}
                _sandbox_game sandbox-game "${COMP_WORDS[COMP_CWORD]}" \
                    "${COMP_WORDS[COMP_CWORD-1]}" 2>/dev/null
                printf '%s\n' "${COMPREPLY[@]}"
            '''
            result = subprocess.run(
                ["bash", "-c", script, "tab", str(ROOT / "completions" / "sandbox-game"), *words],
                env=self.env, cwd=self.base, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()
        self.assertEqual(complete("sandbox-game", "--name", "$"), [odd])
        self.assertFalse((self.base / "PWNED").exists(), "a sandbox name was run as a command")
        self.assertEqual(complete("sandbox-game", str(gamedir), "/game/b"), ["/game/bin/"])
        self.assertFalse((self.base / "PWNED2").exists(), "the game folder was run as a command")

    def prepare_dialog(self, form, launch_with=""):
        self.env["SANDBOX_DIALOG"] = str(ROOT / "tests" / "dialog_recorder.py")
        self.env["DIALOG_RECORD"] = str(self.base / "offered.json")
        self.env["TEST_FORM"] = json.dumps(form)
        self.env["TEST_LAUNCH_WITH"] = launch_with

    def test_stop_script_requires_a_confirmed_gui_response(self):
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        stopped = self.base / "stopped"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{stopped}"\n')
        stub.chmod(0o755)
        self.prepare_dialog([])
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        for response in ("1", "2"):
            self.env["DIALOG_EXIT"] = response
            subprocess.run([str(repo_path("Stop sandboxed game"))], env=self.env,
                           capture_output=True, timeout=15)
            self.assertFalse(stopped.exists())
        self.env["DIALOG_EXIT"] = "0"
        result = subprocess.run([str(repo_path("Stop sandboxed game"))], env=self.env,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stopped.read_text().splitlines(), ["--stop", "game"])

    def preferences(self, form, game=None, gamedir=None, launch_with=""):
        """Simulate edits in the single preferences window; empty form cancels."""
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        for script in ("sandbox-game", "sandbox-game-lib"):
            if not (bindir / script).exists():
                (bindir / script).symlink_to(repo_path(script))
        self.prepare_dialog(form, launch_with)
        game = game or self.game
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(game)
        subprocess.run([str(repo_path("Sandbox game preferences"))], env=self.env,
                       capture_output=True, timeout=15, check=True)
        import runpy
        module = runpy.run_path(str(repo_path("sandbox-game-dialog")))
        state = module["Preferences"](json.loads(Path(self.env["DIALOG_RECORD"]).read_text()))
        if launch_with:
            state.set_runtime("proton" if launch_with == "Proton (Windows .exe)" else "auto")
        def current_first(current, choices):
            return [current] + [c for c in choices if c != current]
        combos = {"Display": current_first(module["DISPLAY_CHOICES"][state.display],
                                          [module["DISPLAY_CHOICES"][d] for d in state.displays]),
                  "MangoHud overlay": ["Off (forced: hangs NW.js)"] if state.engine == "nwjs" else ["Off", "On"]}
        if state.proton_controls:
            combos["Proton version"] = [state.values.get("proton", "auto")]
            combos["Mod loaders"] = ["Off"]
        if state.engine == "nwjs":
            combos["File names"] = current_first("Match exactly" if state.values["casefold"] == "0" else
                                                 "Ignore case, like Windows", ["Ignore case, like Windows", "Match exactly"])
            combos["WebGL"] = current_first("Vulkan" if state.values["webgl"] == "vulkan" else
                                            "Chromium's default", ["Chromium's default", "Vulkan"])
        name = self.cli("--print-name", gamedir or game).stdout.strip()
        settings = self.home / ".config" / "sandbox-game" / "games" / name
        saved = dict(l.split("=", 1) for l in settings.read_text().splitlines() if "=" in l) \
            if settings.exists() else {}
        return combos, saved

    def test_forced_proton_skips_detected_native_launchers(self):
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        config = self.home / ".config" / "sandbox-game"
        (config / "games").mkdir(parents=True)
        (config / "defaults").write_text("launch_with=proton\nproton=GE-Test\nmod_loaders=1\n")
        self.env["PATH"] = "/usr/bin:/bin"
        builds = {
            "pgmmv": "data/project.json", "rgss": "Game.ini",
            "nwjs": "www/index.html", "native": "start.sh",
        }
        for engine, marker in builds.items():
            game = self.base / "games" / engine
            entry = game / marker
            entry.parent.mkdir(parents=True)
            entry.write_text("Library=RGSS301.dll\n")
            exe = game / "game.exe"
            exe.touch()
            for selection in (game, entry, exe):
                with self.subTest(engine=engine, selection=selection):
                    self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(selection)
                    result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                            capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args = recorded.read_text().splitlines()
                    self.assertEqual(args[-2:], [str(game), "/game/game.exe"])
                    self.assertIn("--proton=GE-Test", args)
                    self.assertIn("--mod-loaders", args)
                    self.assertNotIn("--pgmmv", args)
                    self.assertNotIn("--mkxp", args)
        # A per-game auto choice overrides the library's forced Proton.
        (config / "games" / "native").write_text("launch_with=auto\n")
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(game)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(recorded.read_text().splitlines()[-1], "/game/start.sh")
        # Never pass a Linux launcher to Proton when no Windows build exists.
        (config / "games" / "native").write_text("launch_with=proton\n")
        exe.unlink()
        self.env["SANDBOX_DIALOG"] = str(ROOT / "tests" / "dialog_recorder.py")
        error = self.base / "error-dialog"
        self.env["DIALOG_RECORD"] = str(error)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Proton requested, but no Windows .exe", error.read_text())

    def stub_launcher(self, then=""):
        """sandbox-game for the Nautilus scripts: records its arguments, then runs THEN."""
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True, exist_ok=True)
        if not (helpers / "sandbox-game-lib").exists():
            (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.unlink(missing_ok=True)
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n{then}\n')
        stub.chmod(0o755)
        self.env["PATH"] = "/usr/bin:/bin"
        return recorded

    def dotnet_launcher(self):
        """A game folder like EpinelPS's: a .sh starting a .NET launcher, Windows programs beside."""
        game = self.base / "games" / "Epinelps"
        (game / "launcher").mkdir(parents=True)
        (game / "start.sh").write_text("#!/bin/sh\nexec /game/launcher/App\n")
        shutil.copyfile("/bin/true", game / "launcher" / "App")   # a real ELF program, as .NET's starter is
        (game / "launcher" / "App.runtimeconfig.json").write_text(
            '{"runtimeOptions": {"framework": {"name": "Microsoft.NETCore.App", "version": "10.0.0"}}}')
        (game / "launcher" / "Utility.exe").write_text("x")
        return game

    def test_standalone_linux_launcher_is_native_and_script_stays_preferred(self):
        recorded = self.stub_launcher()
        binary = self.game / "Game.x86_64"
        shutil.copyfile("/bin/true", binary)
        binary.chmod(0o755)
        (self.game / "Game.pck").write_bytes(b"pack")
        (self.game / "Game.exe").write_bytes(b"windows")
        for selection in (self.game, binary):
            self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(selection)
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = recorded.read_text().splitlines()
            self.assertEqual(args[-2:], [str(self.game), "/game/Game.x86_64"])
            self.assertFalse(any(arg.startswith("--proton") for arg in args))
        (self.game / "start.sh").write_text("#!/bin/sh\n")
        args = self.launch_with(recorded, self.game, "")
        self.assertEqual(args[-1], "/game/start.sh")
        # A saved Proton override still selects the Windows build.
        args = self.launch_with(recorded, self.game, "launch_with=proton\n")
        self.assertIn("--proton", args)
        self.assertEqual(args[-1], "/game/Game.exe")

    def test_native_binary_permission_repair_only_changes_the_sandbox_overlay(self):
        recorded = self.stub_launcher()
        binary = self.game / "Game ; $(touch unexpected).x86_64"
        shutil.copyfile("/bin/true", binary)
        binary.chmod(0o644)
        args = self.launch_with(recorded, self.game, "")
        command = args[args.index(str(self.game)) + 1:]
        self.assertEqual(command, ["/game/" + binary.name])
        # The backend repairs it, whoever starts it.
        self.assertEqual(self.cli("--headless", self.game, *command).returncode, 0)
        self.assertEqual(binary.stat().st_mode & 0o111, 0)
        captured = self.home / "game-sandboxes/game/overlay/rw" / binary.name
        self.assertTrue(captured.stat().st_mode & 0o100)
        self.assertFalse((self.game / "unexpected").exists())
        self.assertFalse((self.home / "game-sandboxes/game/overlay/rw/unexpected").exists())
        # An update replaces the copy rather than hiding behind it.
        update = self.base / "update"
        shutil.copyfile("/bin/false", update)
        update.chmod(0o644)
        os.utime(update, (1, 1))
        update.replace(binary)
        self.assertEqual(self.cli("--headless", self.game, *command, check=False).returncode, 1)
        self.assertEqual(captured.read_bytes(), Path("/bin/false").read_bytes())
        # With its bit back, the install shows through again.
        binary.chmod(0o755)
        self.assertEqual(self.cli("--headless", self.game, *command, check=False).returncode, 1)
        self.assertFalse(captured.exists())

    def test_data_files_are_never_run_and_scripts_run_through_their_interpreter(self):
        data = self.game / "readme.txt"
        data.write_text("echo SCRIPT-RAN\n")
        result = self.cli("--headless", self.game, "/game/readme.txt", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("SCRIPT-RAN", result.stdout)
        self.assertFalse((self.home / "game-sandboxes/game/overlay/rw/readme.txt").exists())
        recorded = self.stub_launcher()
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(data)
        subprocess.run([str(repo_path("Sandbox game"))], env=self.env, capture_output=True, timeout=15)
        self.assertEqual(recorded.read_text().splitlines()[-1], "/game/readme.txt")
        (self.game / "Game.sh").write_text("#!/bin/sh -e\r\necho \"ran $0\"\n")
        (self.game / "plain.sh").write_text("echo \"plain $0\"\n")
        for script in ("Game.sh", "plain.sh"):
            with self.subTest(script=script):
                result = self.cli("--headless", self.game, "/game/" + script)
                self.assertTrue(result.stdout.endswith(f" /game/{script}\n"), result.stdout)
                self.assertFalse((self.home / "game-sandboxes/game/overlay/rw" / script).exists())

    def test_executable_copy_never_follows_links_the_game_left_in_rw(self):
        (self.game / "bin").mkdir()
        shutil.copyfile("/bin/true", self.game / "bin/Game")
        outside = self.base / "outside"
        outside.mkdir()
        rw = self.home / "game-sandboxes/game/overlay/rw"
        rw.mkdir(parents=True)
        (rw / "bin").symlink_to(outside, target_is_directory=True)
        self.cli("--headless", self.game, "/game/bin/Game", check=False)
        self.assertEqual(list(outside.iterdir()), [])

    def test_executable_copy_checks_its_folders_before_touching_the_copy(self):
        # After a first launch made overlay/rw/bin/Game, the game swaps it for a
        # link to a host folder whose Game matches the stamp: the next launch
        # must neither delete it nor change its mode.
        (self.game / "bin").mkdir()
        binary = self.game / "bin/Game"
        shutil.copyfile("/bin/true", binary)
        binary.chmod(0o644)
        self.assertEqual(self.cli("--headless", self.game, "/game/bin/Game").returncode, 0)
        rw = self.home / "game-sandboxes/game/overlay/rw"
        self.assertTrue((rw / "bin/Game").stat().st_mode & 0o100)
        outside = self.base / "outside"
        shutil.copytree(rw / "bin", outside, copy_function=shutil.copy2)
        (outside / "Game").chmod(0o644)
        os.utime(outside / "Game", ns=(binary.stat().st_atime_ns, binary.stat().st_mtime_ns))
        shutil.rmtree(rw / "bin")
        (rw / "bin").symlink_to(outside, target_is_directory=True)
        binary.chmod(0o755)                 # an install with its bit back: the copy is stale
        self.cli("--headless", self.game, "/game/bin/Game", check=False)
        self.assertTrue((outside / "Game").exists())
        self.assertEqual((outside / "Game").stat().st_mode & 0o777, 0o644)

    def launch_with(self, recorded, game, prefs):
        """Launch GAME from Nautilus with these per-game preferences; the arguments passed on."""
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True, exist_ok=True)
        (config / self.cli("--print-name", game).stdout.strip()).write_text(prefs)
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(game)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return recorded.read_text().splitlines()

    def test_nautilus_security_choices_save_game_defaults_and_inheritance(self):
        (self.game / "start.sh").write_text("#!/bin/sh\n")
        defaults = "separate_uid=systemd\nseccomp_policy=allowlist\nseccomp=enforce\n"
        self.save_prefs(None, defaults)
        self.preferences([])
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["security"]["game"], {})
        self.assertEqual(request["security"]["all"]["separate_uid"], "systemd")
        own = {"separate_uid": "0", "seccomp_policy": "denylist", "seccomp": "log"}
        self.env["TEST_VALUES"] = json.dumps(own)
        self.preferences(["X11, in gamescope (private Xwayland)", "Off", "Off", "This game only"])
        path = self.home / ".config/sandbox-game/games/game"
        for key, value in own.items():
            self.assertIn(f"{key}={value}\n", path.read_text())
        self.assertEqual((path.parent.parent / "defaults").read_text(), defaults)
        self.env["TEST_VALUES"] = json.dumps({"separate_uid": "1", "seccomp": "enforce"})
        self.preferences(["X11, in gamescope (private Xwayland)", "Off", "Off", "All games (defaults)"])
        self.assertIn("separate_uid=1\n", (path.parent.parent / "defaults").read_text())
        self.assertIn("seccomp_policy=allowlist\n", (path.parent.parent / "defaults").read_text())
        self.assertIn("separate_uid=0\n", path.read_text())
        self.env["TEST_VALUES"] = json.dumps(dict.fromkeys(own, ""))
        self.preferences(["X11, in gamescope (private Xwayland)", "Off", "Off", "This game only"])
        self.assertNotIn("separate_uid=", path.read_text())
        self.assertNotIn("seccomp_policy=", path.read_text())
        self.assertNotIn("seccomp=", path.read_text())

    def test_nautilus_keeps_gpu_dri3_and_the_monitor_on_unrelated_saves(self):
        (self.game / "play.exe").touch()
        split = "wayland=1\nwayland_x11=1\nisolation=vtest\n"
        form = ["", "", "", "", "On", "This game only"]
        self.addCleanup(self.env.pop, "SANDBOX_GPU_DRI3", None)
        for variable in ("0", "1"):
            self.env["SANDBOX_GPU_DRI3"] = variable
            for own, defaults in ((None, None), ("0", None), ("1", None), (None, "1"), ("0", "1")):
                with self.subTest(variable=variable, own=own, defaults=defaults):
                    self.save_prefs(None, f"gpu_dri3={defaults}\n" if defaults else "")
                    self.save_prefs("game", split + "primary_monitor=DP-1\n" + (f"gpu_dri3={own}\n" if own else ""))
                    _, saved = self.preferences(form)
                    self.assertEqual((saved["net"], saved.get("gpu_dri3"), saved["primary_monitor"]),
                                     ("1", own, "DP-1"))
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["values"]["primary_monitor"], "DP-1")

    def test_nautilus_keeps_requirements_with_their_own_scopes(self):
        (self.game / "start.sh").write_text("#!/bin/sh\n")
        self.save_prefs(None, "require=\nseccomp=log\nenv=DEFAULT=value=with=equals\n")
        self.save_prefs("game", "require=seccomp\nseccomp=enforce\n")
        self.preferences([])
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["security"]["game"]["require"], "seccomp")
        self.assertEqual(request["security"]["all"]["require"], "")
        self.assertEqual(request["security"]["all"]["env"], "DEFAULT=value=with=equals")
        self.preferences(["X11, in gamescope (private Xwayland)", "Off", "Off", "All games (defaults)"])
        defaults = (self.home / ".config/sandbox-game/defaults").read_text()
        self.assertNotIn("require=seccomp", defaults)
        self.assertIn("seccomp=log", defaults)
        own = (self.home / ".config/sandbox-game/games/game").read_text()
        self.assertIn("require=seccomp", own)
        self.assertIn("seccomp=enforce", own)

    def test_launcher_gives_dotnet_only_to_programs_needing_it(self):
        recorded = self.stub_launcher()
        game = self.dotnet_launcher()
        args = self.launch_with(recorded, game, "dotnet=1\n")
        self.assertEqual(args[-2:], [str(game), "/game/start.sh"])
        self.assertIn("--dotnet", args)
        self.assertNotIn("--dotnet", self.launch_with(recorded, game, "dotnet=0\n"))
        # Opt-in: off unless the preferences say so.
        self.assertNotIn("--dotnet", self.launch_with(recorded, game, ""))
        # Not for a program that brings its own runtime.
        (game / "launcher" / "App.runtimeconfig.json").write_text(
            '{"runtimeOptions": {"includedFrameworks": [{"name": "Microsoft.NETCore.App"}]}}')
        self.assertNotIn("--dotnet", self.launch_with(recorded, game, "dotnet=1\n"))
        # Nor for the Windows programs beside it, run with Proton instead.
        (game / "launcher" / "App.runtimeconfig.json").write_text(
            '{"runtimeOptions": {"framework": {"name": "Microsoft.NETCore.App"}}}')
        self.assertNotIn("--dotnet", self.launch_with(recorded, game, "dotnet=1\nlaunch_with=proton\n"))

    def test_launcher_gives_proton_to_native_programs_only(self):
        recorded = self.stub_launcher()
        game = self.dotnet_launcher()
        self.assertIn("--with-proton=GE-Test", self.launch_with(recorded, game, "with_proton=GE-Test\n"))
        self.assertIn("--with-proton", self.launch_with(recorded, game, "with_proton=auto\n"))
        for prefs in ("with_proton=\n", "", "with_proton=auto\nlaunch_with=proton\n"):
            args = self.launch_with(recorded, game, prefs)
            self.assertFalse([a for a in args if a.startswith("--with-proton")], (prefs, args))

    def test_launcher_passes_lan_preferences_only_with_the_internet(self):
        recorded = self.stub_launcher()
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        args = self.launch_with(recorded, self.game, "net=1\nlan_allow=10.0.50.105:443, 192.168.1.0/24\n")
        self.assertIn("--net", args)
        self.assertIn("--allow-lan=10.0.50.105:443, 192.168.1.0/24", args)
        self.assertNotIn("--lan", args)
        # The whole LAN covers the list.
        args = self.launch_with(recorded, self.game, "net=1\nlan=1\nlan_allow=10.0.50.105\n")
        self.assertIn("--lan", args)
        self.assertFalse([a for a in args if a.startswith("--allow-lan")])
        args = self.launch_with(recorded, self.game, "net=0\nlan=1\nlan_allow=10.0.50.105\n")
        self.assertFalse([a for a in args if a.startswith(("--net", "--lan", "--allow-lan"))], args)

    def test_launcher_passes_hosts_preferences_behind_their_switch(self):
        recorded = self.stub_launcher()
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        args = self.launch_with(recorded, self.game,
                                "private_hosts=1\nhosts_writable=1\n"
                                "hosts=10.0.50.105 a.example b.example, 255.255.221.21 sentry.io,\n")
        for flag in ("--hosts", "--add-host=10.0.50.105 a.example b.example",
                     "--add-host=255.255.221.21 sentry.io", "--hosts-writable"):
            self.assertIn(flag, args)
        self.assertEqual(len([a for a in args if a.startswith("--add-host")]), 2)
        args = self.launch_with(recorded, self.game, "private_hosts=0\nhosts=10.0.0.1 x\nhosts_writable=1\n")
        self.assertFalse([a for a in args if a.startswith(("--hosts", "--add-host"))], args)

    def test_failure_window_points_dotnet_programs_at_the_preference(self):
        self.stub_launcher('echo "You must install .NET to run this application." >&2; exit 131')
        game = self.dotnet_launcher()
        self.env["SANDBOX_DIALOG"] = str(ROOT / "tests" / "dialog_recorder.py")
        self.env["DIALOG_RECORD"] = str(self.base / "shown.json")
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(game)
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        for prefs, hint in (("", 'turn on ".NET runtime" in Sandbox game preferences'),
                            ("dotnet=1\n", "not a version it accepts")):
            (config / "epinelps").write_text(prefs)
            result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 131)
            shown = json.loads((self.base / "shown.json").read_text())
            self.assertEqual(shown[0], "log")
            self.assertTrue(shown[-1].startswith("This is a .NET program" if not prefs else "The sandbox"))
            self.assertIn(hint, shown[-1])
            self.assertIn("You must install .NET", shown[-1])
        # Nothing about .NET for other failures.
        self.stub_launcher("exit 1")
        subprocess.run([str(repo_path("Sandbox game"))], env=self.env, capture_output=True, timeout=15)
        self.assertNotIn(".NET", json.loads((self.base / "shown.json").read_text())[-1])

    def test_preferences_offer_and_save_the_dotnet_runtime(self):
        game = self.dotnet_launcher()
        self.env["TEST_VALUES"] = json.dumps({"dotnet": "1"})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"], game)
        self.assertTrue(json.loads(Path(self.env["DIALOG_RECORD"]).read_text())["dotnet"])
        self.assertEqual(saved["dotnet"], "1")
        # Not offered for a game without such a program.
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        self.preferences([], self.game)
        self.assertFalse(json.loads(Path(self.env["DIALOG_RECORD"]).read_text())["dotnet"])

    def test_preferences_save_proton_for_native_programs(self):
        game = self.dotnet_launcher()
        self.env["TEST_VALUES"] = json.dumps({"with_proton": "auto"})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"], game)
        self.assertEqual(saved["with_proton"], "auto")
        self.env["TEST_VALUES"] = json.dumps({"with_proton": ""})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"], game)
        self.assertNotIn("with_proton", saved)          # none, as the defaults have none

    def test_preferences_save_lan_allowances(self):
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        self.env["TEST_VALUES"] = json.dumps({"lan_allow": "10.0.50.105:443"})
        _, saved = self.preferences(["Native Wayland", "Off", "On", "This game only"])
        self.assertEqual((saved["net"], saved["lan"], saved["lan_allow"]), ("1", "0", "10.0.50.105:443"))
        # Hidden without the internet, the list is kept as it was.
        self.env["TEST_VALUES"] = json.dumps({"lan_allow": ""})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertEqual((saved["net"], saved["lan_allow"]), ("0", "10.0.50.105:443"))
        # A list the window would have refused is not saved however it arrives.
        self.env["TEST_VALUES"] = json.dumps({"lan_allow": "nas.local"})
        with self.assertRaises(subprocess.CalledProcessError) as refused:
            self.preferences(["Native Wayland", "Off", "On", "This game only"])
        self.assertIn(b"nas.local", refused.exception.stderr)
        _, saved = self.preferences([])                  # cancelled: still as before
        self.assertEqual(saved["lan_allow"], "10.0.50.105:443")

    def test_launcher_passes_the_folders_a_game_can_read(self):
        recorded = self.stub_launcher()
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        args = self.launch_with(recorded, self.game, "ro_folders=/mnt/Games/Library:/mnt/ Spaced :: :\n")
        # Names as written, blanks at either end too; empty entries skipped.
        self.assertEqual([a for a in args if a.startswith("--ro-folder")],
                         ["--ro-folder=/mnt/Games/Library", "--ro-folder=/mnt/ Spaced "])
        args = self.launch_with(recorded, self.game, "ro_folders=\n")
        self.assertFalse([a for a in args if a.startswith("--ro-folder")], args)

    def test_preferences_save_the_folders_a_game_can_read(self):
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        inside = self.home / "Games" / "Library"
        self.env["TEST_VALUES"] = json.dumps({"ro_folders": f"/mnt/Games/Library\n\n{inside}\n"})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertEqual(saved["ro_folders"], f"/mnt/Games/Library:{inside}")
        # The window gets them back as saved.
        self.preferences([])
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["values"]["ro_folders"], f"/mnt/Games/Library:{inside}")
        # A folder sandbox-game would refuse is not saved however it arrives.
        for folder in (self.home, "/run/user", self.home / ".config"):
            self.env["TEST_VALUES"] = json.dumps({"ro_folders": f"/mnt/Games/Library\n{folder}"})
            with self.assertRaises(subprocess.CalledProcessError) as refused:
                self.preferences(["Native Wayland", "Off", "Off", "This game only"])
            self.assertIn(str(folder).encode(), refused.exception.stderr)
        _, saved = self.preferences([])
        self.assertEqual(saved["ro_folders"], f"/mnt/Games/Library:{inside}")

    def test_saving_a_game_leaves_it_with_the_defaults_folders(self):
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        config = self.home / ".config" / "sandbox-game"
        config.mkdir(parents=True)
        (config / "defaults").write_text("ro_folders=/mnt/Shared\n")
        _, saved = self.preferences(["Native Wayland", "On", "Off", "This game only"])
        self.assertEqual(saved["mangohud"], "1")
        self.assertNotIn("ro_folders", saved)       # not copied: the game follows the defaults
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["security"]["all"]["ro_folders"], "/mnt/Shared")
        (config / "defaults").write_text("ro_folders=/mnt/Shared:/mnt/Library\n")
        recorded = self.stub_launcher()
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        subprocess.run([str(repo_path("Sandbox game"))], env=self.env, capture_output=True, timeout=15, check=True)
        self.assertEqual([a for a in recorded.read_text().splitlines() if a.startswith("--ro-folder")],
                         ["--ro-folder=/mnt/Shared", "--ro-folder=/mnt/Library"])

    def test_folders_a_game_can_read_keep_out_of_the_home_and_the_sandbox(self):
        link = self.home / "Library" / "run"
        link.parent.mkdir()
        link.symlink_to("/run")
        for folder in (self.home, self.home / "Library" / ".." / "..", self.base, "/", "/usr/share/games",
                       "/etc", "/run/user", "/var/run/user", link / "user", "/tmp/x", "/game",
                       "/game/sub", "/tools", "/proton", "Library", "",
                       # Hidden: settings, keys, agents' sockets.
                       self.home / ".config", self.home / ".ssh", self.home / ".local/share/Steam",
                       self.home / "Games" / ".cache" / "x",
                       # The sandboxes' own: captures, preferences, tools.
                       self.home / "game-sandboxes", self.home / "game-sandboxes" / "other" / "home",
                       self.tools, self.tools / "Cheat Engine"):
            result = self.cli("--ro-folder", folder, "--print-name", self.game, check=False)
            self.assertNotEqual(result.returncode, 0, folder)
            self.assertIn("--ro-folder", result.stderr)
        for folder in (self.home / "Library", self.home / "Downloads" / "Games", self.home / "Games.d",
                       "/mnt/Games/Library", "/run/media/user/Drive/Games", "/srv/games/"):
            self.cli("--ro-folder", folder, "--print-name", self.game)
        # Only a launch needs it to be there.
        result = self.cli("--headless", f"--ro-folder={self.home / 'Missing'}", self.game, "/bin/true",
                          check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no such folder", result.stderr)

    def test_folders_a_game_can_read_are_read_only_at_their_own_paths(self):
        library = self.home / "Games" / "Library"
        (library / "Some Game").mkdir(parents=True)
        (library / "Some Game" / "game.txt").write_text("in the library")
        (self.home / "host-secret").write_text("secret")
        result = self.run_guest(
            f'test "$(cat "{library}/Some Game/game.txt")" = "in the library"\n'
            f'! touch "{library}/planted" 2>/dev/null\n'
            f'! touch "{library}/Some Game/game.txt" 2>/dev/null\n'
            f'test ! -e "{self.home}/host-secret"\n'
            # The rest of the home is still the sandbox's own, and writable.
            f'echo saved > "{self.home}/save.txt"\n',
            "--ro-folder", library)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((library / "planted").exists())
        self.assertEqual((library / "Some Game" / "game.txt").read_text(), "in the library")
        self.assertEqual(self.home.joinpath("save.txt").exists(), False)
        name = self.cli("--print-name", self.game).stdout.strip()
        self.assertEqual((self.home / "game-sandboxes" / name / "home" / "save.txt").read_text(), "saved\n")

    def test_folders_inside_folders_are_both_shown_whatever_their_order(self):
        library = self.home / "Games" / "Library"
        (library / "Drive").mkdir(parents=True)
        (library / "Drive" / "game.txt").write_text("on the drive")
        (library / "top.txt").write_text("top")
        result = self.run_guest(f'test "$(cat "{library}/Drive/game.txt")" = "on the drive"\n'
                                f'test "$(cat "{library}/top.txt")" = top',
                                "--ro-folder", library / "Drive", "--ro-folder", library)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_binds_into_the_home_refuse_a_link_the_game_left_there(self):
        library = self.home / "Games" / "Library"
        library.mkdir(parents=True)
        extra = self.base / "extra"
        extra.mkdir()
        name = self.cli("--print-name", self.game).stdout.strip()
        captured = self.home / "game-sandboxes" / name / "home"
        captured.mkdir(parents=True)
        # Left by the game on an earlier run: the mount would follow it.
        (captured / "Games").symlink_to("../../../../run")
        for options in (("--ro-folder", library), ("--ro", extra, library)):
            result = self.cli("--headless", *options, self.game, "/bin/true", check=False)
            self.assertNotEqual(result.returncode, 0, options)
            self.assertIn("symbolic link", result.stderr)

    def test_read_only_binds_reach_into_the_home(self):
        # --ro used to come before the home, which then covered anything
        # bound inside it.
        source = self.base / "extra"
        source.mkdir()
        (source / "file").write_text("extra")
        result = self.run_guest(f'test "$(cat "{self.home}/.config/extra/file")" = extra',
                                "--ro", source, self.home / ".config" / "extra")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_game_settings_leave_hidden_defaults_alone(self):
        # Hidden behind the Internet switch, the LAN settings are not the
        # game's to save: written with built-in values, they would override
        # the defaults for that game from then on.
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        config = self.home / ".config" / "sandbox-game"
        config.mkdir(parents=True)
        (config / "defaults").write_text("lan=1\nlan_allow=10.0.50.105\nhosts_writable=1\n")
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertEqual(saved["net"], "0")
        for key in ("lan", "lan_allow", "hosts_writable"):
            self.assertNotIn(key, saved)
        # What the game's own file already has is kept, hidden or not.
        settings = config / "games" / self.cli("--print-name", self.game).stdout.strip()
        settings.write_text(settings.read_text() + "lan=0\n")
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertEqual(saved["lan"], "0")

    def test_preferences_save_hosts_entries(self):
        (self.game / "run.sh").write_text("#!/bin/sh\n")
        self.env["TEST_VALUES"] = json.dumps({
            "private_hosts": "1", "hosts": "10.0.50.105 a.example\n255.255.221.21 sentry.io",
            "hosts_writable": "1"})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertEqual((saved["private_hosts"], saved["hosts"], saved["hosts_writable"]),
                         ("1", "10.0.50.105 a.example, 255.255.221.21 sentry.io", "1"))
        # Hidden behind their switch, the entries are kept as they were.
        self.env["TEST_VALUES"] = json.dumps({"private_hosts": "0", "hosts": ""})
        _, saved = self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertEqual(saved["private_hosts"], "0")
        self.assertEqual(saved["hosts"], "10.0.50.105 a.example, 255.255.221.21 sentry.io")
        self.env["TEST_VALUES"] = json.dumps({"private_hosts": "1", "hosts": "sentry.io 255.255.221.21"})
        with self.assertRaises(subprocess.CalledProcessError) as refused:
            self.preferences(["Native Wayland", "Off", "Off", "This game only"])
        self.assertIn(b"sentry.io", refused.exception.stderr)

    def test_runtime_choice_updates_preferences_and_can_be_cancelled(self):
        (self.game / "www").mkdir()
        (self.game / "www" / "index.html").touch()
        (self.game / "game.exe").touch()
        combos, saved = self.preferences([
            "Native Wayland", "On", "GE-Test", "Off", "Off", "This game only"
        ], launch_with="Proton (Windows .exe)")
        self.assertEqual(saved["launch_with"], "proton")
        self.assertEqual(saved["proton"], "GE-Test")
        self.assertEqual(saved["mangohud"], "1")
        self.assertIn("Proton version", combos)
        self.assertNotIn("Native Wayland, in gamescope", combos["Display"])
        self.assertNotIn("File names", combos)
        self.assertNotIn("WebGL", combos)
        # Cancelling the main form must not save the tentative runtime choice.
        combos, cancelled = self.preferences([], launch_with="Automatic")
        self.assertEqual(cancelled, saved)
        self.assertNotIn("Proton version", combos)
        self.assertIn("File names", combos)
        self.assertIn("Off (forced: hangs NW.js)", combos["MangoHud overlay"])
        _, automatic = self.preferences([
            "Native Wayland", "", "", "", "Off", "This game only"
        ], launch_with="Automatic")
        self.assertEqual(automatic["launch_with"], "auto")
        self.assertEqual(automatic["proton"], "GE-Test")

    def test_display_choices_save_what_they_say(self):
        # One Display choice, saved as the keys the launcher reads. X11 in
        # gamescope is gamescope=0: the launcher puts gamescope around private
        # Xwayland itself, and a later switch to Wayland does not find it
        # pinned on.
        def save(display):
            return self.preferences([display, "Off", "Newest installed (auto)", "Off", "Off",
                                     "This game only"])[1]
        keys = lambda d: (d["wayland"], d["gamescope"], d["host_x11"])
        self.assertEqual(keys(save("X11, in gamescope (private Xwayland)")), ("0", "0", "0"))
        self.assertEqual(keys(save("Native Wayland")), ("1", "0", "0"))
        self.assertEqual(keys(save("Native Wayland, in gamescope")), ("1", "1", "0"))
        self.assertEqual(keys(save("Host X11 (other X apps can watch and control it)")),
                         ("0", "0", "1"))

    def test_default_display_follows_the_defaults_after_saving(self):
        config = self.home / ".config" / "sandbox-game"
        config.mkdir(parents=True)
        (config / "defaults").write_text("wayland=1\n")
        form = lambda display: [display, "Off", "Newest installed (auto)", "Off", "Off", "This game only"]
        _, saved = self.preferences(form("X11, in gamescope (private Xwayland)"))
        self.assertEqual(saved["wayland"], "0")
        _, saved = self.preferences(form("Default"))
        self.assertTrue({"wayland", "wayland_x11", "gamescope", "host_x11"}.isdisjoint(saved))
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["security"]["all"], {"wayland": "1"})

    def test_preferences_window_learns_the_sandboxs_remembered_uid_backend(self):
        form = ["", "Off", "Newest installed (auto)", "Off", "Off", "This game only"]
        self.preferences(form)
        request = lambda: json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request()["uid_backend"], "")
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        capture.mkdir(parents=True)
        (capture / "managed-uid").write_text("1\n")
        self.preferences(form)
        self.assertEqual(request()["uid_backend"], "systemd")

    def test_split_display_is_saved_and_forwarded_to_the_cli(self):
        (self.game / "play.exe").touch()
        self.env["TEST_VALUES"] = json.dumps({"x11_exe": "Vendor Launcher.exe"})
        _, saved = self.preferences(["Native Wayland + private X11 (split)", "Off", "auto", "Off", "Off",
                                     "This game only"])
        self.assertEqual((saved["wayland"], saved["wayland_x11"], saved["gamescope"]), ("1", "1", "0"))
        self.assertEqual(saved["x11_exe"], "Vendor Launcher.exe")
        recorded = self.stub_launcher()
        args = self.launch_with(recorded, self.game, "".join(f"{key}={value}\n" for key, value in saved.items()))
        self.assertIn("--wayland-x11", args)
        self.assertIn("--x11-exe=Vendor Launcher.exe", args)
        self.assertNotIn("--wayland", args)

    def test_preferences_offer_only_what_the_game_can_do(self):
        all_four = ["Native Wayland", "Native Wayland, in gamescope",
                    "X11, in gamescope (private Xwayland)",
                    "Host X11 (other X apps can watch and control it)"]
        # A Windows game: Wine's Wayland driver cannot run inside gamescope,
        # so that is not offered -- and one saved with it opens as what it
        # gets, X11 in gamescope.
        proton = self.base / "games" / "Win"
        proton.mkdir()
        (proton / "game.exe").write_text("x")
        name = self.cli("--print-name", proton).stdout.strip()
        config = self.home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        (config / name).write_text("wayland=1\ngamescope=1\n")
        combos, _ = self.preferences([], proton)                 # cancelled: nothing saved
        self.assertEqual(combos["Display"][0], "X11, in gamescope (private Xwayland)")
        self.assertEqual(sorted(combos["Display"]), sorted((set(all_four) - {all_four[1]}) |
                         {"Native Wayland + private X11 (split)"}))
        self.assertIn("Proton version", combos)
        self.assertEqual(combos["Mod loaders"][0], "Off")
        # A Ren'Py build without SDL's Wayland driver: X11 only.
        renpy = self.base / "games" / "Old"
        lib = renpy / "lib" / f"py3-linux-{os.uname().machine}"
        lib.mkdir(parents=True)
        (renpy / "renpy").mkdir()
        (renpy / "Old.sh").write_text("#!/bin/sh\n")
        (lib / "librenpython.so").write_bytes(b"\0SDL X11 video driver\0")
        combos, _ = self.preferences([], renpy)
        self.assertEqual(sorted(combos["Display"]), sorted(all_four[2:]))
        self.assertNotIn("Proton version", combos)            # not a Proton game
        self.assertNotIn("Mod loaders", combos)
        # A native game that can do Wayland gets all four, and no Proton row.
        native = self.base / "games" / "Native"
        native.mkdir()
        (native / "run.sh").write_text("#!/bin/sh\n")
        combos, _ = self.preferences([], native)
        self.assertEqual(sorted(combos["Display"]), sorted(all_four))
        self.assertNotIn("Proton version", combos)
        self.assertNotIn("File names", combos)                # not an NW.js game
        self.assertNotIn("WebGL", combos)

    def test_nwjs_games_choose_file_name_case_and_webgl(self):
        rpgm = self.base / "games" / "Rpgm"
        (rpgm / "www").mkdir(parents=True)
        (rpgm / "www" / "index.html").write_text("")
        combos, _ = self.preferences([], rpgm)                  # the defaults
        self.assertEqual(combos["File names"][0], "Ignore case, like Windows")
        self.assertEqual(combos["WebGL"][0], "Chromium's default")
        _, saved = self.preferences(["Native Wayland", "", "Match exactly", "Vulkan", "Off",
                                     "This game only"], rpgm)
        self.assertEqual((saved["casefold"], saved["webgl"]), ("0", "vulkan"))
        combos, saved = self.preferences(["Native Wayland", "", "", "", "Off",
                                          "This game only"], rpgm)
        self.assertEqual((combos["File names"][0], combos["WebGL"][0]),
                         ("Match exactly", "Vulkan"))
        self.assertEqual((saved["casefold"], saved["webgl"]), ("0", "vulkan"))  # kept

    def env_values(self, args, key):
        """Values assigned to KEY for the game in order: bwrap --setenv first,
        then any inner-domain env KEY=VALUE assignments right before the inner
        sandbox-landlock."""
        vals = [args[i + 2] for i, a in enumerate(args)
                if a == "--setenv" and args[i + 1] == key]
        layers = [i for i, a in enumerate(args)
                  if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"]]
        if len(layers) == 2:
            sep = max(i for i in range(layers[0], layers[1]) if args[i] == "--")
            inner_env = args[sep + 1:layers[1]]
            if inner_env[:1] == ["env"]:
                prefix = key + "="
                vals.extend(a[len(prefix):] for a in inner_env[1:] if a.startswith(prefix))
        return vals

    def recorded_args(self, *options):
        """Record the final bwrap invocation; no display/audio service is used."""
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        recorder = bindir / "bwrap"
        recorder.write_text(RECORDING_BWRAP)
        recorder.chmod(0o755)
        gs = bindir / "gamescope"
        gs.write_text("#!/bin/sh\nexit 99\n")
        gs.chmod(0o755)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        # A real Unix socket satisfies validation without a real compositor;
        # made once, however many times a test records.
        if not (self.runtime / "wayland-0").exists():
            import socket
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(str(self.runtime / "wayland-0"))
            self.addCleanup(sock.close)
        self.env["WAYLAND_DISPLAY"] = "wayland-0"
        self.env["DISPLAY"] = ":123"
        return json.loads(self.cli(*options, self.game, "/bin/true").stdout)

    def discord_scripts(self):
        """A sandbox-game in a temp folder, with a stand-in Discord helper
        beside it: the stand-in records its arguments and PID, and when
        given --ready-fd it makes the --listen socket and writes ready.
        Beside the script is where helper() looks first, so the stand-in
        is the one a launch runs, bridge or no bridge in the checkout."""
        scripts = self.base / "discord-scripts"
        scripts.mkdir(exist_ok=True)
        for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                     "sandbox-landlock", "sandbox-attach"):
            shutil.copy2(repo_path(name), scripts / name)
        log = self.base / "discord-helper.log"
        self.env["DISCORD_STUB_LOG"] = str(log)
        stub = scripts / "sandbox-discord-bridge"
        stub.write_text(
            "#!/usr/bin/env -S python3 -I\n"
            "import os, socket, sys, time\n"
            "with open(os.environ['DISCORD_STUB_LOG'], 'a', encoding='utf-8') as f:\n"
            "    f.write('%d %s\\n' % (os.getpid(), ' '.join(sys.argv[1:])))\n"
            "args = sys.argv[1:]\n"
            "listener = None\n"
            "if '--listen' in args:\n"
            "    listener = socket.socket(socket.AF_UNIX)\n"
            "    listener.bind(args[args.index('--listen') + 1])\n"
            "    listener.listen(1)\n"
            "if '--ready-fd' in args:\n"
            "    fd = int(args[args.index('--ready-fd') + 1])\n"
            "    os.write(fd, b'ready\\n')\n"
            "    os.close(fd)\n"
            "while True:\n"
            "    time.sleep(0.05)\n", encoding="utf-8")
        stub.chmod(0o755)
        return scripts / "sandbox-game", log

    def discord_recorded(self, *options, open_descriptors=False,
                         missing_helper=False, warning_boundary=False):
        """Record bwrap's arguments for a launch of the copied sandbox-game."""
        script, log = self.discord_scripts()
        if missing_helper:
            (script.parent / "sandbox-discord-bridge").unlink()
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        recorder = bindir / "bwrap"
        # The helper of detect mode starts just before the game, and ends with
        # it: this one lasts until the helper has recorded its call.
        wait = "detect" in options and not missing_helper
        recorder.write_text('#!/usr/bin/python3\nimport json,os,sys,time\n'
                            'if sys.argv[1:] == ["--help"]: print("--overlay")\n'
                            'else:\n'
                            '    print(json.dumps(sys.argv[1:]))\n'
                            f'    for _ in range(200 if {wait} else 0):\n'
                            f'        if os.path.exists({str(log)!r}) and os.path.getsize({str(log)!r}): break\n'
                            '        time.sleep(0.05)\n')
        recorder.chmod(0o755)
        gs = bindir / "gamescope"
        gs.write_text("#!/bin/sh\nexit 99\n")
        gs.chmod(0o755)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        if not (self.runtime / "wayland-0").exists():
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(str(self.runtime / "wayland-0"))
            self.addCleanup(sock.close)
        self.env["WAYLAND_DISPLAY"] = "wayland-0"
        self.env["DISPLAY"] = ":123"
        command = [str(script), *options, str(self.game), "/bin/true"]
        if open_descriptors:
            # Descriptors naming the script itself survive sandbox-game's
            # sweep of inherited ones (it keeps only its own script), so
            # 10-13 are still open when the ready descriptor is taken.
            wrapper = bindir / "sandbox-game-open-fds"
            wrapper.write_text("#!/bin/bash\n"
                               f'exec 10<"{script}" 11<"{script}" '
                               f'12<"{script}" 13<"{script}"\n'
                               f'exec "{script}" "$@"\n')
            wrapper.chmod(0o755)
            command = [str(wrapper), *options, str(self.game), "/bin/true"]
        if warning_boundary:
            self.env["SANDBOX_WARNING_BOUNDARY"] = str(self.base / "discord-boundary")
            with open(self.base / "discord-stderr.log", "wb") as stderr:
                result = subprocess.run(command, env=self.env, stdout=subprocess.PIPE,
                                        stderr=stderr, text=True,
                                        stdin=subprocess.DEVNULL, timeout=20)
        else:
            result = subprocess.run(command, env=self.env, capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout), log

    def discord_calls(self, log):
        if not log.exists():
            return []
        calls = []
        for line in log.read_text(encoding="utf-8").splitlines():
            pid, rest = line.split(" ", 1)
            calls.append((int(pid), rest.split()))
        return calls

    def assert_discord_helper_gone(self, pid):
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            except PermissionError:
                pass
            time.sleep(0.05)
        self.fail(f"Discord helper {pid} is still running")

    def test_discord_flags_are_checked_before_anything_starts(self):
        app_id = "123456789012345678"
        cases = [
            (("--discord", "whenever"), "--discord must be off, detect or full"),
            (("--discord=whenever",), "--discord must be off, detect or full"),
            (("--discord",), "--discord needs off, detect or full"),
            (("--discord", "detect", "--discord-app-id", "123"),
             "--discord-app-id must be a Discord application ID: 17 to 20 digits"),
            (("--discord", "full", "--discord-app-id=12345678901234567890x"),
             "--discord-app-id must be a Discord application ID: 17 to 20 digits"),
            (("--discord", "detect", "--discord-app-id="),
             "--discord-app-id must be a Discord application ID: 17 to 20 digits"),
            (("--discord-app-id", app_id), "it needs --discord detect or full"),
            (("--discord", "off", "--discord-app-id", app_id),
             "it needs --discord detect or full"),
        ]
        for options, message in cases:
            with self.subTest(options=options):
                result = self.cli(*options, "--headless", self.game, "/bin/true",
                                  check=False)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn(message, result.stderr)

    def test_discord_helper_runs_and_full_binds_its_socket(self):
        app_id = "123456789012345678"
        dest = f"{self.runtime}/discord-ipc-0"

        def pairs(args):
            return list(zip(args, args[1:]))

        def binds(args):
            return [(args[i + 1], args[i + 2]) for i, a in enumerate(args)
                    if a == "--ro-bind"]

        def value(argv, option):
            return argv[argv.index(option) + 1] if option in argv else None

        # Full, under gamescope: the helper is started early enough to
        # make its socket, bwrap binds it where clients look, and the
        # inner Landlock domain may connect to that one socket.
        args, log = self.discord_recorded("--discord", "full",
                                          "--discord-app-id", app_id)
        (pid, argv), = self.discord_calls(log)
        self.assertEqual(value(argv, "--name"), "game")
        self.assertEqual(value(argv, "--mode"), "full")
        self.assertEqual(value(argv, "--app-id"), app_id)
        listen = value(argv, "--listen")
        self.assertTrue(listen.endswith("/discord-ipc-0"), argv)
        self.assertIsNotNone(value(argv, "--ready-fd"), argv)
        self.assertTrue(value(argv, "--attach-cmd").endswith("/sandbox-attach"), argv)
        self.assertIn((listen, dest), binds(args))
        self.assertIn(("--ro", dest), pairs(args))
        self.assertIn(("--unix-connect", dest), pairs(args))
        self.assert_discord_helper_gone(pid)
        log.unlink()

        # Detect: the helper runs, with no socket and nothing bound.
        args, log = self.discord_recorded("--discord", "detect")
        (pid, argv), = self.discord_calls(log)
        self.assertEqual(value(argv, "--mode"), "detect")
        self.assertNotIn("--listen", argv)
        self.assertNotIn("--app-id", argv)
        self.assertNotIn(dest, [dst for _, dst in binds(args)])
        self.assert_discord_helper_gone(pid)
        log.unlink()

        # Off, the default spelled out: no helper runs at all.
        args, log = self.discord_recorded("--discord", "off")
        self.assertEqual(self.discord_calls(log), [])
        self.assertNotIn(dest, [dst for _, dst in binds(args)])

    def test_preferences_discord_round_trip_keeps_app_id(self):
        # The window is answered with no change: the saved Discord mode
        # and application ID reach it, and are still in the file after.
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        for script in ("sandbox-game", "sandbox-game-lib"):
            (bindir / script).symlink_to(repo_path(script))
        name = self.cli("--print-name", self.game).stdout.strip()
        games = self.home / ".config" / "sandbox-game" / "games"
        games.mkdir(parents=True)
        settings = games / name
        app_id = "1493468373311422615"
        settings.write_text(f"discord=detect\ndiscord_app_id={app_id}\n")
        self.prepare_dialog(["X11, in gamescope (private Xwayland)", "", "", "",
                             "", "This game only"])
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(self.game)
        result = subprocess.run([str(repo_path("Sandbox game preferences"))],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        request = json.loads(Path(self.env["DIALOG_RECORD"]).read_text())
        self.assertEqual(request["values"].get("discord"), "detect")
        self.assertEqual(request["values"].get("discord_app_id"), app_id)
        saved = settings.read_text().splitlines()
        self.assertIn("discord=detect", saved)
        self.assertIn(f"discord_app_id={app_id}", saved)

    def test_discord_full_binds_socket_with_caller_descriptors_open(self):
        # Descriptors 10-13 already open in the caller must not push the
        # ready descriptor onto one start_discord_helper closes (14):
        # full mode still makes its socket and binds it.
        def value(argv, option):
            return argv[argv.index(option) + 1] if option in argv else None

        args, log = self.discord_recorded("--discord", "full", open_descriptors=True)
        calls = self.discord_calls(log)
        self.assertEqual(len(calls), 1, calls)   # a failed full start retries as detect
        (pid, argv), = calls
        self.assertEqual(value(argv, "--mode"), "full")
        self.assertEqual(value(argv, "--ready-fd"), "17")
        listen = value(argv, "--listen")
        dest = f"{self.runtime}/discord-ipc-0"
        binds = [(args[i + 1], args[i + 2]) for i, a in enumerate(args)
                 if a == "--ro-bind"]
        self.assertIn((listen, dest), binds)
        self.assert_discord_helper_gone(pid)

    def test_discord_full_socket_path_fits_long_sandbox_name(self):
        # A 100-character name put the socket path past the 107-byte Unix
        # socket limit in the per-launch folder; the short folder of its
        # own keeps it within the limit and is removed afterwards.
        def value(argv, option):
            return argv[argv.index(option) + 1] if option in argv else None

        name = "a" * 100
        args, log = self.discord_recorded("--discord", "full", "--name", name)
        (pid, argv), = self.discord_calls(log)
        self.assertEqual(value(argv, "--name"), name)
        self.assertEqual(value(argv, "--mode"), "full")
        listen = value(argv, "--listen")
        self.assertLessEqual(len(listen.encode()), 107, listen)
        self.assertIn("/sandbox-game-sockets/discord.", listen)
        self.assertNotIn(name, listen)
        dest = f"{self.runtime}/discord-ipc-0"
        binds = [(args[i + 1], args[i + 2]) for i, a in enumerate(args)
                 if a == "--ro-bind"]
        self.assertIn((listen, dest), binds)
        self.assertFalse(Path(listen).parent.exists(),
                         "the Discord socket folder was left behind")
        self.assert_discord_helper_gone(pid)

    def test_discord_missing_helper_warning_precedes_boundary(self):
        # With no helper beside the script, its warning is printed before
        # the recorded warning-boundary offset in every mode, so the
        # Nautilus launcher turns it into a notification.
        for mode in ("detect", "full"):
            with self.subTest(mode=mode):
                self.discord_recorded("--discord", mode, missing_helper=True,
                                      warning_boundary=True)
                offset = int((self.base / "discord-boundary").read_text().strip())
                log = (self.base / "discord-stderr.log").read_bytes()
                warning = b"sandbox-discord-bridge not found"
                self.assertIn(warning, log)
                self.assertIn(warning, log[:offset])

    def test_old_overlay_layers_move_under_overlay_intact(self):
        capture = self.home / "game-sandboxes" / "game"
        (capture / "rw" / "bin").mkdir(parents=True)
        (capture / "rw" / "bin" / "Game").write_text("changed")
        (capture / "work" / "in flight").mkdir(parents=True)
        (capture / "work" / "in flight" / "part").write_text("kept")
        self.recorded_args()
        self.assertFalse((capture / "rw").exists())
        self.assertFalse((capture / "work").exists())
        self.assertEqual((capture / "overlay/rw/bin/Game").read_text(), "changed")
        self.assertEqual((capture / "overlay/work/in flight/part").read_text(), "kept")

    def test_an_old_layer_beside_overlay_stops_the_launch(self):
        # Which rw/ holds the game's changes is not for the launch to guess;
        # going on would hide the old one's files for good.
        capture = self.home / "game-sandboxes" / "both"
        (capture / "rw").mkdir(parents=True)
        (capture / "rw" / "save").write_text("old save")
        (capture / "overlay" / "rw").mkdir(parents=True)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", "--name", "both", str(self.game), "/bin/true"],
            env=self.env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("both overlay/ and an old rw/", result.stderr)
        self.assertEqual((capture / "rw" / "save").read_text(), "old save")

    def test_a_failed_overlay_move_stops_the_launch_without_touching_data(self):
        capture = self.home / "game-sandboxes" / "old"
        (capture / "rw").mkdir(parents=True)
        (capture / "rw" / "save").write_text("save")
        (capture / "work").mkdir()
        bindir = self.base / "mv-bin"
        bindir.mkdir()
        (bindir / "mv").write_text("#!/bin/sh\nexit 1\n")
        (bindir / "mv").chmod(0o755)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", "--name", "old", str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot move", result.stderr)
        self.assertEqual((capture / "rw" / "save").read_text(), "save")
        self.assertTrue((capture / "work").is_dir())
        self.assertFalse((capture / "overlay").exists())

    def test_a_move_that_fails_after_one_layer_puts_the_first_back(self):
        capture = self.home / "game-sandboxes" / "old"
        (capture / "rw").mkdir(parents=True)
        (capture / "rw" / "save").write_text("save")
        (capture / "work" / "part").mkdir(parents=True)
        (capture / "work" / "part" / "file").write_text("kept")
        bindir = self.base / "mv-bin"
        bindir.mkdir()
        (bindir / "mv").write_text(
            '#!/bin/sh\nfor a in "$@"; do last=$a; done\n'
            'case "$last" in */work) exit 1;; esac\nexec /bin/mv "$@"\n')
        (bindir / "mv").chmod(0o755)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", "--name", "old", str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot move", result.stderr)
        self.assertEqual((capture / "rw" / "save").read_text(), "save")
        self.assertEqual((capture / "work" / "part" / "file").read_text(), "kept")
        self.assertFalse((capture / "overlay").exists())

    def test_expand_environment_detection_survives_sigpipe(self):
        # The switch is named early in a long help text. Piped into grep -q,
        # which leaves at the first match, systemd-run died of SIGPIPE on its
        # next write, pipefail failed the test and the switch was left out.
        self.recorded_args()                          # sets up PATH and bin/
        log = self.base / "systemd-run.log"
        systemd_run = self.base / "bin" / "systemd-run"
        systemd_run.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --help ]; then\n'
            '    printf -- "--expand-environment=BOOL\\n"; sleep 0.3\n'
            '    i=0; while [ $i -lt 2000 ]; do printf "%064d\\n" 0; i=$((i+1)); done\n'
            '    exit 0\n'
            'fi\n'
            f'printf "%s\\n" "$*" >> {str(log)!r}\n'
            'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
        systemd_run.chmod(0o755)
        self.recorded_args()
        launch = log.read_text().splitlines()[-1]
        self.assertTrue("--expand-environment=no" in launch.split(),
                        "the scope was started without --expand-environment=no")

    def test_hardware_identifiers_are_covered(self):
        # World-readable, and each enough to tell this machine apart: monitor
        # EDIDs, disk serials in SCSI VPD pages, LUKS and LVM UUIDs, and
        # Thunderbolt device IDs. Checked against what this machine has.
        import glob
        patterns = ("/sys/class/drm/card*-*/edid", "/sys/bus/thunderbolt/devices/*/unique_id",
                    "/sys/bus/scsi/devices/*/vpd_pg80", "/sys/bus/scsi/devices/*/vpd_pg83",
                    "/sys/bus/scsi/devices/*/vpd_pg89", "/sys/class/ata_device/dev*/id",
                    "/sys/class/input/*/phys", "/sys/class/power_supply/*/uevent",
                    "/sys/class/net/*/brforward", "/sys/class/net/*/bonding_slave/perm_hwaddr",
                    "/sys/class/net/*/bonding/ad_partner_mac", "/proc/config.gz",
                    "/sys/block/*/dm/uuid", "/sys/block/*/dm/name", "/sys/class/block/*/uevent", "/sys/class/input/input*/uevent",
                    "/sys/bus/hid/devices/*/uevent", "/sys/class/leds/*/trigger", "/proc/keys",
                    "/proc/bus/input/devices", "/sys/class/net/*/bridge/bridge_id")
        present = {os.path.realpath(f) for p in patterns for f in glob.glob(p)
                   if os.access(f, os.R_OK)}
        if not present:
            self.skipTest("none of these identifiers on this machine")
        args = self.recorded_args()
        empty = str(self.home / "game-sandboxes" / "game" / ".empty")
        covered = {args[i + 2] for i, a in enumerate(args)
                   if a == "--ro-bind-try" and args[i + 1] == empty}
        self.assertEqual(present - covered, set())

    def test_identifiers_no_test_machine_has_are_covered(self):
        # The test above sees only what the machine it runs on has.
        root = self.base / "machine"
        files = [
            "proc/bus/input/devices", "proc/config.gz", "proc/keys",
            "sys/class/bluetooth/hci0/address", "sys/class/input/input7/uevent",
            "sys/class/input/input7/phys", "sys/class/input/input7/uniq",
            "sys/bus/hid/devices/0005:054C:0CE6.0001/uevent", "sys/class/leds/input7::capslock/trigger",
            "sys/class/net/br0/address", "sys/class/net/br0/brforward",
            "sys/class/net/br0/bridge/bridge_id", "sys/class/net/br0/bridge/root_id",
            "sys/class/net/eth0/bonding_slave/perm_hwaddr", "sys/class/net/bond0/bonding/ad_partner_mac",
            "sys/class/ieee80211/phy0/macaddress", "sys/class/power_supply/BAT0/serial_number",
            "sys/class/power_supply/BAT0/uevent", "sys/class/drm/card0-DP-1/edid",
            "sys/bus/thunderbolt/devices/0-1/unique_id", "sys/bus/scsi/devices/0:0:0:0/vpd_pg80",
            "sys/bus/scsi/devices/0:0:0:0/vpd_pg83", "sys/bus/scsi/devices/0:0:0:0/vpd_pg89",
            "sys/class/ata_device/dev1.0/id", "sys/block/dm-0/dm/uuid", "sys/block/dm-0/dm/name",
            "sys/class/nvme/nvme0/serial", "sys/bus/usb/devices/1-1/serial"]
        for name in files + ["sys/class/power_supply/BAT0/capacity", "sys/class/net/br0/mtu"]:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text("x\n")
        code = "ID_FILES=()" + repo_path("sandbox-game").read_text().split("\nID_FILES=()", 1)[1].split("\nBATTERIES=()", 1)[0]
        code = re.sub(r"(?<=[ (])/(proc|sys)/", rf"{root}/\1/", code)
        covered = subprocess.run(["bash", "-euc", 'ID_ARGS=(); CAP=/cap; GVISOR=0\n' + code + '\nprintf "%s\\n" "${ID_ARGS[@]}"'],
                                 capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual({p for p in covered if p.startswith(str(root))}, {str(root / f) for f in files})

    def test_only_the_batteries_of_wireless_devices_are_hidden(self):
        # Those are named after the device's address; a laptop's own is what
        # SDL and Wine tell a game about.
        sys_dir = self.base / "sys"
        listed = sys_dir / "class/power_supply"
        listed.mkdir(parents=True)
        for name, device, scope in (("BAT0", "acpi", None), ("AC", "acpi", "System"),
                                    ("hid-c0:ff:ee:12:34:56-battery", "bt", "Device"),
                                    # Not every driver has a scope to tell.
                                    ("hid-c0:ff:ee:12:34:57-battery", "bt2", None)):
            folder = sys_dir / "devices" / device / "power_supply" / name
            folder.mkdir(parents=True)
            if scope:
                (folder / "scope").write_text(scope + "\n")
            (listed / name).symlink_to(f"../../devices/{device}/power_supply/{name}")
        code = "BATTERIES=()" + repo_path("sandbox-game").read_text().split("\nBATTERIES=()", 1)[1].split("\n\n", 1)[0]
        run = lambda before="": subprocess.run(["bash", "-euc", "ID_ARGS=()\n" + before + code.replace("/sys/", f"{sys_dir}/")
                                      + '\nprintf "%s\\n" "${ID_ARGS[@]}"'], capture_output=True, text=True,
                                     check=True).stdout.split()
        hidden, hidden2 = (str(sys_dir / f"devices/{d}/power_supply") for d in ("bt", "bt2"))
        self.assertEqual(run(), [
            "--tmpfs", hidden, "--remount-ro", hidden,
            "--tmpfs", hidden2, "--remount-ro", hidden2, "--tmpfs", str(listed),
            "--symlink", "../../devices/acpi/power_supply/AC", str(listed / "AC"),
            "--symlink", "../../devices/acpi/power_supply/BAT0", str(listed / "BAT0"),
            "--remount-ro", str(listed)])
        for n in "67":
            (listed / f"hid-c0:ff:ee:12:34:5{n}-battery").unlink()
        self.assertEqual(run(), [])
        # One that goes between two looks at it ends no launch.
        bat0 = ["--symlink", "../../devices/acpi/power_supply/BAT0", str(listed / "BAT0")]
        self.assertEqual(run('cat() { rm -f "${1%/scope}"; return 1; }\n'),
                         ["--tmpfs", str(listed), *bat0, "--remount-ro", str(listed)])
        (listed / "AC").symlink_to("../../devices/acpi/power_supply/AC")
        self.assertEqual(run('readlink() { return 1; }\n'), [])

    def test_the_filesystem_does_not_tell_its_uuid(self):
        # Any open file answers some of these on btrfs, ext4, xfs and FAT.
        # With high bits set, which the kernel would drop, they are the same.
        (self.game / "probe.py").write_text(
            "import ctypes, os\n"
            "libc, buf = ctypes.CDLL(None, use_errno=True), ctypes.create_string_buffer(8192)\n"
            "fd = os.open(os.environ['HOME'], os.O_RDONLY)\n"
            "for request in (0x8400941F, 0xD000941E, 0x81F8943C, 0x81E8943C, 0x81009431, 0x80111500, 0x80811501, 0x18400941F):\n"
            "    print(libc.syscall(%d, fd, ctypes.c_ulong(request), buf), ctypes.get_errno())\n"
            % {"x86_64": 16}.get(os.uname().machine, 29))
        got = self.run_guest("python3 /game/probe.py").stdout.split("\n")[:-1]
        self.assertEqual(got, [f"-1 {errno.ENOTTY}"] * 8)
        # The filesystem here answers its own alone, so the filter is asked
        # about the others: EXT4_IOC_GETFSUUID, FAT_IOCTL_GET_VOLUME_ID,
        # XFS_IOC_FSGEOMETRY, _V4 and _V1, that last one as 32-bit code has it.
        for policy in ("denylist", "allowlist"):
            program = subprocess.run([str(repo_path("sandbox-seccomp"))], capture_output=True, check=True,
                                     env={**self.env, "SANDBOX_SECCOMP_POLICY": policy}).stdout
            tables = ((0xC000003E, 16), (0x40000003, 54)) if os.uname().machine == "x86_64" else ((0xC00000B7, 29),)
            for arch, ioctl in tables:
                for request in (0x8008662C, 0x80047213, 0x8100587E, 0x8070587C, 0x80705864, 0x806C5864):
                    with self.subTest(policy=policy, arch=hex(arch), request=hex(request)):
                        self.assertEqual(verdict(program, arch, ioctl, 3, request), 0x50000 | errno.ENOTTY)
                self.assertEqual(verdict(program, arch, ioctl, 3, 0x5401), 0x7FFF0000)    # TCGETS

    def test_a_device_gone_by_the_start_does_not_fail_it(self):
        # bwrap cannot cover what is not there, in a /sys mounted read-only.
        source = repo_path("sandbox-game").read_text()
        function = "drop_gone_devices() {" + source.split("\ndrop_gone_devices() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        # Values that look like options, elsewhere on the command line and here.
        before = ["bwrap", "--setenv", "A", "--tmpfs", "--ro-bind-try", "/cap/.empty", "/gone"]
        after = ["--setenv", "B", "--ro-bind-try", "--tmpfs", "/sys/devices/gone", "--chdir", "/game"]
        kept = ["--hostname", "localhost", "--ro-bind", "/cap/machine-id", "/etc/machine-id",
                "--ro-bind-try", "/cap/.empty", "/sys/class/net/lo/address",
                "--tmpfs", "/sys/devices/system", "--remount-ro", "/sys/devices/system",
                "--tmpfs", "/sys/class/net", "--symlink", "--tmpfs", "/sys/devices/gone",
                "--remount-ro", "/sys/class/net"]
        gone = ["--ro-bind-try", "/cap/.empty", "/sys/class/net/gone/address",
                "--tmpfs", "/sys/devices/gone/power_supply", "--remount-ro", "/sys/devices/gone/power_supply"]
        covers = kept[:8] + gone[:3] + kept[8:12] + gone[3:] + kept[12:]
        result = subprocess.run(["bash", "-euc", f'ID_AT=$1; shift; ID_ARGS=( "${{@:ID_AT + 1:{len(covers)}}}" ); '
                                 'BWRAP=( "$@" )\n' + function + 'drop_gone_devices; printf "%s\\n" "${BWRAP[@]}"',
                                 "bash", str(len(before)), *before, *covers, *after],
                                capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(result, before + kept + after)

    def test_a_launch_leaves_out_devices_that_are_gone(self):
        # One that goes away right after it was listed.
        self.recorded_args()                          # sets up PATH and bin/
        stub = self.base / "bin" / "realpath"
        stub.write_text(f'#!/bin/sh\n{shutil.which("realpath")} "$@"\n'
                        '[ "$1" != -z ] || printf "/sys/devices/gone/address\\0"\n')
        stub.chmod(0o755)
        args = self.recorded_args()
        self.assertIn("--ro-bind-try", args)
        self.assertNotIn("/sys/devices/gone/address", args[:args.index("--chdir")])

    def test_attach_socket_is_made_above_the_game(self):
        # Under gamescope the game's sandbox-landlock runs in gamescope's
        # domain when it makes the socket: that layer may write there, the
        # game's may not. Without gamescope it is made before any layer.
        def layers(args):
            starts = [i for i, a in enumerate(args)
                      if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"]]
            return [args[i + 1:args.index("--", i)] for i in starts]
        def pairs(layer):
            return list(zip(layer, layer[1:]))
        args = self.recorded_args()                            # gamescope
        self.assertIn(("--dir", "/run/sandbox-attach"), pairs(args))
        outer, inner = layers(args)
        self.assertIn(("--rw", "/run/sandbox-attach"), pairs(outer))
        self.assertNotIn(("--attach", "/run/sandbox-attach"), pairs(outer))
        self.assertIn(("--attach", "/run/sandbox-attach"), pairs(inner))
        self.assertNotIn("/run/sandbox-attach", [b for a, b in pairs(inner) if a != "--attach"])
        (only,) = layers(self.recorded_args("--wayland"))
        self.assertEqual([b for a, b in pairs(only) if b == "/run/sandbox-attach"],
                         ["/run/sandbox-attach"])
        self.assertIn(("--attach", "/run/sandbox-attach"), pairs(only))

    def test_title_bars_get_the_desktops_button_layout(self):
        # GTK-drawn title bars read their buttons from GNOME's settings, which
        # are not in the sandbox: that one value goes in, read-only, through
        # GLib's keyfile backend. Anything but a plain layout stays out.
        self.recorded_args()                          # sets up PATH and bin/
        gsettings = self.base / "bin" / "gsettings"
        keyfile = str(self.home / ".config" / "glib-2.0" / "settings" / "keyfile")
        saved = self.home / "game-sandboxes" / "game" / "gsettings"
        def with_layout(output, *options):
            gsettings.write_text(f"#!/bin/sh\nprintf '%s\\n' {output!r}\n")
            gsettings.chmod(0o755)
            saved.unlink(missing_ok=True)
            return self.recorded_args(*options)
        args = with_layout("'appmenu:minimize,maximize,close'")
        i = args.index(keyfile)
        self.assertEqual(args[i - 2:i], ["--ro-bind", str(saved)])
        self.assertIn("GSETTINGS_BACKEND", args)
        self.assertEqual(saved.read_text(), "[org/gnome/desktop/wm/preferences]\n"
                                            "button-layout='appmenu:minimize,maximize,close'\n")
        self.assertNotIn("GSETTINGS_BACKEND", with_layout("'close'\n[evil]\nkey=1"))
        self.assertNotIn("GSETTINGS_BACKEND", with_layout("'appmenu:close'", "--headless"))

    def test_default_display_is_private(self):
        import socket
        pipewire = socket.socket(socket.AF_UNIX)
        pipewire.bind(str(self.runtime / "pipewire-0"))
        self.addCleanup(pipewire.close)
        args = self.recorded_args()
        self.assertIn("gamescope", args)
        self.assertNotIn("/tmp/.Xauthority", args)
        self.assertNotIn("DISPLAY", args)
        # Audio is always on: games that find no sound device refuse to start.
        self.assertIn(str(self.runtime / "pulse"), args)
        self.assertTrue([a for a in args if Path(a).name == "pipewire-0"
                         and Path(a).parent.parent.name == "sandbox-game-sockets"])
        self.assertIn("--dev", args)
        for option in ("--unshare-user", "--disable-userns", "--seccomp"):
            self.assertIn(option, args)

    def test_gamescope_taskbar_helper_only_reaches_the_outer_command(self):
        helper = self.home / ".local/lib/sandbox-game/gamescope-app-id.so"
        helper.parent.mkdir(parents=True, exist_ok=True)
        helper.touch()
        args = self.recorded_args("--name", "Some-Game", "--env=LD_PRELOAD=/game/own.so")
        inside = "/run/gamescope-app-id.so"
        i = args.index(str(helper))
        self.assertEqual(args[i - 1:i + 2], ["--ro-bind", str(helper), inside])
        gs = args.index("gamescope")
        self.assertEqual(args[gs - 2:gs], ["LD_PRELOAD=" + inside,
                                          "SANDBOX_GAMESCOPE_APP_ID=sandbox-game-Some-Game"])
        self.assertNotIn("LD_PRELOAD=/game/own.so", args[:gs])
        self.assertEqual(self.env_values(args, "LD_PRELOAD"), ["/game/own.so"])
        for mode in ("--wayland", "--headless", "--host-x11"):
            self.assertNotIn(str(helper), self.recorded_args(mode))

    def test_gamescope_alone_is_told_of_the_desktop_socket(self):
        # Under gamescope the desktop's Wayland socket goes in away from the
        # runtime dir, named only in gamescope's environment, and the game's
        # own Landlock layer below gamescope connects to sockets only where it
        # may write -- which is nowhere above that one.
        host, inside = str(self.runtime / "wayland-0"), "/run/host-wayland/wayland-0"
        args = self.recorded_args()
        source = next(args[i + 1] for i in range(len(args) - 2)
                      if args[i] == "--ro-bind" and args[i + 2] == inside)
        self.assertNotEqual(source, host)
        self.assertEqual(Path(source).parent.parent.name, "sandbox-game-sockets")
        self.assertNotIn("WAYLAND_DISPLAY", args)       # not for the sandbox as a whole
        gs = args.index("gamescope")
        self.assertEqual(args[gs - 2:gs], ["env", "WAYLAND_DISPLAY=" + inside])
        inner = args.index("--", gs) + 1
        self.assertEqual(args[inner], "/run/sandbox-landlock")
        rules = args[inner + 1:args.index("--", inner)]
        for option in ("--unix-connect-where-writable", "--no-abstract-scope"):
            self.assertIn(option, rules)
        writable = [rules[k + 1] for k, r in enumerate(rules) if r == "--rw"]
        self.assertFalse([w for w in writable if inside == w or inside.startswith(w.rstrip("/") + "/")],
                         "a writable rule covers the desktop's socket")
        self.assertEqual(args[-1], "/bin/true")
        # Native Wayland talks to the desktop directly, as before.
        direct = self.recorded_args("--wayland")
        source = next(direct[i + 1] for i in range(len(direct) - 2)
                      if direct[i] == "--ro-bind" and direct[i + 2] == host)
        self.assertNotEqual(source, host)
        self.assertEqual(Path(source).parent.parent.name, "sandbox-game-sockets")
        self.assertNotIn("--unix-connect-where-writable", direct)

    def test_inner_domain_connects_only_where_it_may_write(self):
        # What keeps the game off the desktop's socket: from the inner layer, a
        # socket under a read-only rule refuses the connection; one under a
        # writable rule (gamescope's own, sound) takes it. The outer layer,
        # gamescope's, reaches both.
        landlock = str(repo_path("sandbox-landlock"))
        if subprocess.run([landlock, "--has-unix-connect"]).returncode != 0:
            self.skipTest("this kernel's Landlock cannot restrict connecting to sockets")
        import socket
        (self.base / "ro").mkdir()
        (self.base / "rw").mkdir()
        servers = []
        for path in (self.base / "ro" / "wayland-0", self.base / "rw" / "gamescope-0"):
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(str(path))
            srv.listen()
            self.addCleanup(srv.close)
            servers.append(str(path))
        probe = self.base / "try.py"
        probe.write_text("import socket, sys\n"
                         "for p in sys.argv[1:]:\n"
                         "    c = socket.socket(socket.AF_UNIX)\n"
                         "    try: c.connect(p); print('connected')\n"
                         "    except OSError as e: print(e.strerror.replace(' ', '_'))\n")
        rules = ["--ro", "/usr", "--ro", "/proc", "--ro", str(probe), "--ro", str(ROOT),
                 "--ro", str(self.base / "ro"), "--rw", str(self.base / "rw")]
        outer = subprocess.run([landlock, *rules, "--", sys.executable, str(probe), *servers],
                               capture_output=True, text=True, timeout=15).stdout.split()
        inner = subprocess.run([landlock, *rules, "--", landlock, *rules,
                                "--unix-connect-where-writable", "--no-abstract-scope", "--",
                                sys.executable, str(probe), *servers],
                               capture_output=True, text=True, timeout=15).stdout.split()
        self.assertEqual(outer, ["connected", "connected"])
        self.assertEqual(inner, ["Permission_denied", "connected"])
        # --unix-connect: that one socket, and nothing else where it is.
        probe.write_text(probe.read_text() + "try: open(sys.argv[1] + '-new', 'w'); print('created')\n"
                         "except OSError as e: print(e.strerror.replace(' ', '_'))\n")
        granted = subprocess.run([landlock, *rules, "--", landlock, *rules, "--unix-connect", servers[0],
                                  "--unix-connect-where-writable", "--no-abstract-scope", "--",
                                  sys.executable, str(probe), *servers],
                                 capture_output=True, text=True, timeout=15).stdout.split()
        self.assertEqual(granted, ["connected", "connected", "Permission_denied"])

    def test_sockets_in_shared_folders_stay_out_of_reach(self):
        # Read-only does not keep anyone from connecting to a socket.
        shared = Path(tempfile.mkdtemp(prefix="sandbox-game-shared-", dir="/var/tmp"))
        self.addCleanup(shutil.rmtree, shared)
        servers = []
        for name in ("agent", "wanted"):
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(str(shared / name))
            srv.listen()
            self.addCleanup(srv.close)
            servers.append(str(shared / name))
        (self.game / "try.py").write_text(
            "import os, socket, sys\n"
            "own = os.path.expanduser('~/own')\n"
            "srv = socket.socket(socket.AF_UNIX); srv.bind(own); srv.listen()\n"
            "for p in sys.argv[1:] + [own]:\n"
            "    try: socket.socket(socket.AF_UNIX).connect(p); print('connected')\n"
            "    except OSError as e: print(e.strerror.replace(' ', '_'))\n"
            "os.unlink(own)\n")
        if subprocess.run([str(repo_path("sandbox-landlock")), "--has-unix-connect"]).returncode != 0:
            self.skipTest("this kernel's Landlock cannot restrict connecting to sockets")
        # One handed over by itself is there to be used.
        got = self.cli("--headless", "--ro-folder", shared, "--ro", servers[1], "/run/wanted", self.game,
                       "/usr/bin/python3", "/game/try.py", servers[0], "/run/wanted").stdout.split()
        self.assertEqual(got, ["Permission_denied", "connected", "connected"])
        # In gamescope the game has a domain of its own, inside the display's.
        args = self.recorded_args("--ro", servers[1], "/run/wanted")
        inner = args[args.index("--unix-connect-where-writable") - 2:]
        self.assertEqual(inner[:2], ["--unix-connect", "/run/wanted"])
        # The desktop's X server, through the relay's folder, and no other there.
        args = self.recorded_args("--host-x11", "--ro-folder", shared)
        self.assertEqual([b for a, b in zip(args, args[1:]) if a == "--unix-connect"],
                         ["/run/sandbox-host-x11/X123"])

    def test_inner_landlock_domain_keeps_out_of_its_parent(self):
        # The layer below gamescope: from inside it, gamescope's descriptors
        # are out of reach -- neither pidfd_getfd nor /proc/PID/fd. The parent
        # lets any process trace it, so Yama's ptrace_scope is not what says no.
        probe = self.base / "steal.py"
        probe.write_text(
            "import ctypes, os, subprocess, sys\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "if sys.argv[1] == 'parent':\n"
            "    held = os.open('/etc/hostname', os.O_RDONLY)\n"
            "    libc.prctl(0x59616d61, ctypes.c_ulong(-1), 0, 0, 0)\n"
            "    sys.exit(subprocess.run(sys.argv[2:] + [sys.executable, __file__, 'child',\n"
            "                            str(os.getpid()), str(held)]).returncode)\n"
            "pid, fd = int(sys.argv[2]), int(sys.argv[3])\n"
            "got = libc.syscall(438, os.pidfd_open(pid), fd, 0)\n"
            "try:\n"
            "    os.close(os.open(f'/proc/{pid}/fd/{fd}', os.O_RDONLY)); via_proc = True\n"
            "except OSError:\n"
            "    via_proc = False\n"
            "print(got >= 0, via_proc)\n")
        landlock = str(repo_path("sandbox-landlock"))
        rules = ["--ro", "/usr", "--ro", "/proc", "--ro", "/etc", "--ro", str(self.base),
                 "--ro", str(ROOT)]
        def steal(*inner):
            return subprocess.run([landlock, *rules, "--", sys.executable, str(probe), "parent",
                                   *inner], capture_output=True, text=True, timeout=15).stdout.split()
        if steal() != ["True", "True"]:
            self.skipTest("taking a parent's descriptor is refused here even in one domain")
        self.assertEqual(steal(landlock, *rules, "--no-abstract-scope", "--"), ["False", "False"])

    def test_playback_only_server_replaces_the_desktop_sockets(self):
        # With the sandbox sound server up, the game gets its socket alone --
        # never the PipeWire one, which would get around it.
        import socket
        (self.runtime / "sandbox-pulse").mkdir()
        sock = socket.socket(socket.AF_UNIX)
        sock.bind(str(self.runtime / "sandbox-pulse" / "native"))
        sock.listen()
        self.addCleanup(sock.close)
        args = self.recorded_args()
        bind = args.index(str(self.runtime / "sandbox-pulse" / "native"))
        self.assertEqual(args[bind - 1:bind + 2], ["--ro-bind",
                         str(self.runtime / "sandbox-pulse" / "native"),
                         str(self.runtime / "pulse" / "native")])
        self.assertNotIn(str(self.runtime / "pipewire-0"), args)
        self.assertNotIn(str(self.runtime / "pulse"), args)

    def test_games_can_play_but_not_record(self):
        # Against the real sandbox sound server (install.sh --restrict-audio).
        # Every refusal is checked by trying, not by reading permissions:
        # WirePlumber links streams with its own rights, whatever a client can
        # see, so only a recording that comes back empty proves anything.
        real_rt = os.environ.get("XDG_RUNTIME_DIR")
        if not real_rt or not Path(real_rt, "sandbox-pulse", "native").is_socket():
            self.skipTest("no playback-only sound server (install.sh --restrict-audio)")
        if not all(shutil.which(t) for t in ("pactl", "pacat", "parec")):
            self.skipTest("pactl, pacat and parec are needed (pulseaudio-utils)")
        self.env["XDG_RUNTIME_DIR"] = real_rt
        # Something else playing, outside the sandbox, silently: a stream the
        # game could try to record on its own.
        other = subprocess.Popen(["pacat", "--playback", "--volume=0",
                                  "--client-name=sandbox-test-other",
                                  "--stream-name=sandbox-test-title", "/dev/zero"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(other.wait)
        self.addCleanup(other.terminate)
        import time
        time.sleep(0.5)
        # Recording has to fail, and fail at once: a stream merely left
        # unlinked would hang every Proton game's start-up for 30 s, since
        # Wine opens one to probe formats. timeout's 124 means it hung.
        result = self.run_guest(r'''
            set +e    # refusals are what is being checked for
            recorded() {
                timeout 5 parec --raw "$@" > /tmp/recorded 2>/dev/null
                rc=$?
                printf '%s:%s' "$(wc -c < /tmp/recorded)" "$rc"
            }
            other=$(pactl list short sink-inputs 2>/dev/null | head -n1 | cut -f1)
            printf 'seen=%s\n' "$(pactl list sink-inputs clients 2>/dev/null | grep -c sandbox-test)"
            printf 'clients=%s\n' "$(pactl list short clients 2>/dev/null | wc -l)"
            printf 'play=%s\n' "$(head -c 96000 /dev/zero | timeout 5 pacat --playback --raw \
                                   >/dev/null 2>&1; echo $?)"
            printf 'module=%s\n' "$(pactl load-module module-null-sink >/dev/null 2>&1; echo $?)"
            printf 'mic=%s\n' "$(recorded -d @DEFAULT_SOURCE@)"
            printf 'monitor=%s\n' "$(recorded -d @DEFAULT_MONITOR@)"
            printf 'other=%s\n' "$( [ -n "$other" ] && recorded --monitor-stream="$other" || echo none)"
        ''')
        seen = dict(line.split("=", 1) for line in result.stdout.split())
        self.assertEqual(seen["play"], "0", "playback failed")
        self.assertNotEqual(seen["module"], "0", "the game could load a sound server module")
        # Other applications' streams and clients: titles, programs, PIDs.
        # The one client left is the game's own pactl.
        self.assertEqual(seen["seen"], "0", "the game could see another application's stream")
        self.assertEqual(seen["clients"], "1", "the game could see other clients")
        for what, label in (("mic", "the microphone"), ("monitor", "what is playing"),
                            ("other", "another app's stream")):
            if seen[what] == "none":
                continue
            recorded, rc = seen[what].split(":")
            self.assertEqual(recorded, "0", f"the game recorded {label}")
            self.assertNotEqual(rc, "124", f"recording {label} hung instead of failing")

    def test_gpu_render_nodes_only(self):
        # Drawing needs the render nodes. The card nodes add modesetting, and
        # with it far more of the driver: under gamescope they are there only
        # because it will not start unless the driver reports one, and
        # Landlock lets nothing open them; without gamescope they are not there.
        def landlock_rules(args):
            start = next(i for i, a in enumerate(args)
                         if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"])
            rules = args[start + 1:args.index("--", start)]
            return list(zip(rules[::2], rules[1::2]))
        cards = [str(c) for c in Path("/dev").glob("dri/card*")]
        args = self.recorded_args()                            # gamescope
        self.assertNotIn("/dev/dri", args)
        for node in Path("/dev").glob("dri/renderD*"):
            self.assertIn(str(node), args)
            self.assertIn(("--rw", str(node)), landlock_rules(args))
        for card in cards:
            self.assertIn(card, args)
            self.assertNotIn(("--rw", card), landlock_rules(args))
        native = self.recorded_args("--wayland")
        self.assertFalse([a for a in native if a.startswith("/dev/dri/card")])
        self.env["SANDBOX_GPU_CARD"] = "1"
        if Path("/dev/dri").is_dir():
            self.assertIn("/dev/dri", self.recorded_args())

    def test_virtualized_gpu_refuses_the_host_x_server(self):
        # The host X server answers DRI3Open with a render node of its own,
        # opened outside the game's Landlock domain; only a private display
        # can be used, so --host-x11 is refused before anything starts.
        self.env["DISPLAY"] = ":123"
        result = self.cli("--virtual-gpu", "--host-x11", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot be combined with --host-x11", result.stderr)

    def test_virtualized_gpu_refuses_the_card_nodes(self):
        # The mode exists to keep the game off the GPU's nodes; asking for
        # both makes no sense and is refused before anything starts.
        self.env["SANDBOX_GPU_CARD"] = "1"
        self.addCleanup(self.env.pop, "SANDBOX_GPU_CARD", None)
        result = self.cli("--virtual-gpu", "--headless", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot be combined with SANDBOX_GPU_CARD=1", result.stderr)

    def test_virtualized_gpu_server_starts_inside_the_scope(self):
        # Server and game share the scope's memory, CPU and task limits: the
        # wrapper, which starts the server and then bwrap, is the command the
        # scope runs -- not something started beside it.
        bindir = self.venus_stub()
        scope_log = self.base / "scope.log"
        systemd_run = bindir / "systemd-run"
        systemd_run.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --help ]; then printf -- "--expand-environment=BOOL\\n"; exit 0; fi\n'
            f'printf "%s\\n" "$@" >> {str(scope_log)!r}\n'
            'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
        systemd_run.chmod(0o755)
        self.recorded_args("--virtual-gpu")
        lines = scope_log.read_text().splitlines()
        at = max(i for i, line in enumerate(lines) if line == "--unit")
        scope_opts = lines[at:lines.index("--", at)]
        self.assertIn("MemoryHigh=72%", scope_opts)
        self.assertIn("MemoryMax=80%", scope_opts)
        command = lines[lines.index("--", at) + 1:]
        self.assertEqual(Path(command[0]).name, "python3")
        self.assertEqual(command[1], "-I")
        self.assertEqual(Path(command[2]).name, "server.py")
        env_at = command.index("env")
        self.assertEqual(command[env_at + 1], "-i")
        self.assertTrue(any(Path(arg).name == "bwrap" for arg in command[env_at:]),
                        f"bwrap is not in the scope's command: {command}")

    def venus_stub(self, fail=False):
        """A virgl_test_server on PATH, the Xwayland the mode wraps, and a
        stub virtio ICD when libvulkan_virtio is not installed on the host."""
        if not Path(VIRTIO_ICD).exists():
            scripts = self.base / "venus-scripts"
            scripts.mkdir(exist_ok=True)
            for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock",
                         "sandbox-attach", "sandbox-uid"):
                shutil.copy2(repo_path(name), scripts / name)
            (scripts / "virtual-gpu").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            icd = scripts / "virtio_icd.json"
            icd.write_text("{}\n")
            src = (repo_path("sandbox-game")).read_text()
            old = 'VIRTIO_ICD="/usr/share/vulkan/icd.d/virtio_icd.$(uname -m).json"'
            self.assertIn(old, src)
            sg = scripts / "sandbox-game"
            sg.write_text(src.replace(old, f'VIRTIO_ICD="{icd}"', 1))
            sg.chmod(0o755)
            self.sandbox_game = sg
            self.virtio_icd = str(icd)
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        server = bindir / "virgl_test_server"
        if fail:
            server.write_text("#!/bin/sh\nexit 1\n")
        else:
            # Reports how the wrapper started it -- environment, descriptors,
            # cwd, seccomp and no_new_privs -- on the log, then binds its
            # socket and listens, as the real server does.
            server.write_text(r'''#!/usr/bin/python3
import json, os, socket, sys, time
path = sys.argv[sys.argv.index("--socket-path") + 1]
status = open("/proc/self/status").read()
print("DUMP " + json.dumps({
    "env": dict(os.environ),
    "fds": sorted(int(f) for f in os.listdir("/proc/self/fd")),
    "cwd": os.getcwd(),
    "noprivs": "NoNewPrivs:\t1\n" in status,
    "seccomp": next(line.split()[1] for line in status.splitlines()
                    if line.startswith("Seccomp:")),
}), flush=True)
try:
    os.unlink(path)
except OSError:
    pass
sock = socket.socket(socket.AF_UNIX)
sock.bind(path)
sock.listen(8)
time.sleep(600)
''')
        server.chmod(0o755)
        xwayland = bindir / "Xwayland"
        xwayland.write_text("#!/bin/sh\nexit 0\n")
        xwayland.chmod(0o755)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        root = ROOT if self.sandbox_game == repo_path("sandbox-game") else self.sandbox_game.parent
        self.no_glamor = root / "virtual-gpu/xwayland-no-glamor"
        return bindir

    def test_virtualized_gpu_serves_the_game_through_a_socket(self):
        # --virtual-gpu: the game's Vulkan goes to a render server of
        # the launch's own over a Unix socket, so its Landlock domain gets no
        # render node rules, and the variables that send it there reach the
        # game's domain alone -- never gamescope, which draws on the GPU
        # itself. Under it, its Xwayland is started without glamor, so DRI3
        # cannot hand X11 clients a render node opened outside the game's
        # domain. See virtual-gpu/dri3_open_probe.py.
        bindir = self.venus_stub()
        args = self.recorded_args("--virtual-gpu")

        sock = "/run/sandbox-venus/venus.sock"
        triples = list(zip(args, args[1:], args[2:]))
        bound = [t for t in triples if t[0] == "--ro-bind" and t[2] == sock]
        self.assertEqual(len(bound), 1, "the render server's socket is not read-only bound into the game")
        self.assertFalse([t for t in triples if t[0] == "--bind" and t[2] == sock],
                         "the render server's socket must not be bound read-write")
        host_sock = Path(bound[0][1])
        self.assertEqual(host_sock.name, "venus.sock")
        self.assertEqual(host_sock.parent.name, "sock")
        self.assertEqual(host_sock.parent.parent.parent, self.runtime / "sandbox-venus",
                         "the socket must live outside sandbox-game/ in sandbox-venus/")
        self.assertIn(("--ro-bind", str(self.no_glamor),
                       "/usr/bin/Xwayland"), triples)
        self.assertIn(("--ro-bind", str(bindir / "Xwayland"), "/run/xwayland-real"), triples)

        # The game's domain is the second Landlock starter, after gamescope's;
        # its variables are set for gamescope's child, just before it.
        gs = args.index("gamescope")
        game_at = args.index("--", gs) + 1
        inner = args.index("/run/sandbox-landlock", gs)
        outer, game = args[:game_at], args[game_at:inner]
        for env in ("VK_DRIVER_FILES=" + self.virtio_icd, "VN_DEBUG=vtest",
                    "VTEST_SOCKET_NAME=" + sock):
            self.assertIn(env, game)
        self.assertFalse([a for a in outer
                          if any(a == k or a.startswith(k + "=")
                                 for k in ("VK_DRIVER_FILES", "VN_DEBUG",
                                           "VTEST_SOCKET_NAME"))],
                         f"the render server's variables reached gamescope's domain: {outer}")

        # Render nodes are gamescope's rules, never the game's; the game gets
        # one rule for the socket instead. Both layers' rules, not the bwrap
        # arguments, so the assertion is about Landlock.
        def rules_at(start):
            tokens = args[start + 1:args.index("--", start)]
            out = []
            i = 0
            while i < len(tokens):
                if tokens[i] in ("--unix-connect-where-writable", "--no-abstract-scope",
                                 "--gamescope-on-demand"):
                    out.append((tokens[i], ""))
                    i += 1
                else:
                    out.append((tokens[i], tokens[i + 1]))
                    i += 2
            return out
        layers = [i for i, a in enumerate(args)
                  if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"]]
        self.assertEqual(len(layers), 2)
        outer_rules = rules_at(layers[0])
        inner_rules = rules_at(layers[1])
        self.assertIn(("--ro", sock), outer_rules)
        self.assertNotIn(("--rw", sock), outer_rules)
        self.assertIn(("--unix-connect", sock), inner_rules)
        nodes = [*Path("/dev").glob("dri/renderD*"), *Path("/dev").glob("nvidia*")]
        for node in nodes:
            self.assertIn(("--rw", str(node)), outer_rules)
            self.assertNotIn(("--rw", str(node)), inner_rules)

        # How the server itself was started: a clean environment, only the
        # three standard descriptors, no new privileges, the launch's seccomp
        # filter, and none of the launcher's own environment.
        log = self.home / "game-sandboxes/game/venus-server.log"
        dumps = [json.loads(line[len("DUMP "):]) for line in log.read_text().splitlines()
                 if line.startswith("DUMP ")]
        self.assertEqual(len(dumps), 1)
        seen = dumps[0]
        self.assertLessEqual(max(seen["fds"]), 3,
                             f"the server kept descriptors from the launcher: {seen['fds']}")
        self.assertEqual(seen["cwd"], "/")
        self.assertTrue(seen["noprivs"], "the server runs without no_new_privs")
        self.assertEqual(seen["seccomp"], "2", "the server runs without a seccomp filter")
        self.assertEqual(seen["env"].get("VK_LOADER_DRIVERS_DISABLE"), "*lvp*,*virtio*")
        self.assertEqual(seen["env"].get("VK_LOADER_LAYERS_DISABLE"), "~implicit~")
        self.assertEqual(seen["env"].get("VK_LOADER_LAYERS_ALLOW"), "VK_LAYER_MESA_device_select")
        self.assertEqual(seen["env"].get("XDG_CACHE_HOME"), "/run/venus-cache")
        self.assertEqual(seen["env"].get("MESA_SHADER_CACHE_MAX_SIZE"), "4G")
        for leaked in ("HOME", "VK_DRIVER_FILES", "VTEST_SOCKET_NAME", "VN_DEBUG",
                       "DISPLAY", "WAYLAND_DISPLAY", "MANGOHUD", "REVIEW_SECRET",
                       "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS"):
            self.assertNotIn(leaked, seen["env"], f"the server inherited {leaked}")

        # Its shader cache: one per game, outside everything bound into the
        # game, so the game cannot plant entries for the host driver.
        cache = self.home / "game-sandboxes/game/venus-cache"
        self.assertTrue(cache.is_dir())
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
        self.assertEqual(seen["env"].get("MESA_SHADER_CACHE_DIR"), "/run/venus-cache")
        self.assertNotIn("MESA_SHADER_CACHE_DISABLE", seen["env"])
        self.assertFalse([a for a in args if a.startswith(str(cache))],
                         "the server's shader cache is bound into the game")

        # A minimal bwrap rootfs of its own: never --dev-bind / / or $HOME,
        # filtered read-only /etc, only the socket subfolder (not server.py/
        # server.json) and shader cache, pre-compiled --seccomp 9 BPF, plus
        # Landlock fs,scope and --unix-connect-where-writable.
        server_bwraps = [json.loads(line) for line in
                         (self.base / "bin/server-bwrap.log").read_text().splitlines()]
        self.assertEqual(len(server_bwraps), 1)
        sb = server_bwraps[0]
        sb_options = sb[:sb.index("--")]
        sb_triples = list(zip(sb_options, sb_options[1:], sb_options[2:]))
        self.assertNotIn(("--dev-bind", "/", "/"), sb_triples)
        self.assertNotIn(("--bind", "/", "/"), sb_triples)
        self.assertFalse([t for t in sb_triples
                          if t[0] in ("--bind", "--ro-bind", "--dev-bind")
                          and (t[1] == str(self.home) or t[1] == str(host_sock.parent.parent))],
                         f"the server bwrap mounted $HOME or VENUS_DIR: {sb_options}")
        for flag in ("--unshare-all", "--unshare-user", "--disable-userns",
                     "--die-with-parent", "--new-session"):
            self.assertIn(flag, sb_options)
        sb_pairs = list(zip(sb_options, sb_options[1:]))
        self.assertIn(("--seccomp", "9"), sb_pairs)
        self.assertIn(("--ro-bind", "/usr", "/usr"), sb_triples)
        self.assertIn(("--tmpfs", "/etc"), sb_pairs)
        self.assertIn(("--remount-ro", "/etc"), sb_pairs)
        self.assertIn(("--proc", "/proc"), sb_pairs)
        self.assertIn(("--dev", "/dev"), sb_pairs)
        self.assertIn(("--tmpfs", "/dev/shm"), sb_pairs)
        self.assertIn(("--bind", str(host_sock.parent), "/run/venus-sock"), sb_triples)
        self.assertIn(("--bind", str(cache), "/run/venus-cache"), sb_triples)
        self.assertIn(("--chdir", "/"), sb_pairs)
        command = sb[sb.index("--") + 1:]
        self.assertEqual(command[0], "/run/sandbox-landlock",
                         "the server's bwrap should load seccomp via --seccomp and exec sandbox-landlock directly")
        req_at = command.index("--require")
        self.assertEqual(command[req_at + 1], "fs,scope")
        ll_opts = command[command.index("/run/sandbox-landlock") + 1:command.index("--", 1)]
        self.assertIn("--unix-connect-where-writable", ll_opts)
        server_rules = []
        i = 0
        while i < len(ll_opts):
            if ll_opts[i] == "--unix-connect-where-writable":
                i += 1
            else:
                server_rules.append((ll_opts[i], ll_opts[i + 1]))
                i += 2
        self.assertIn(("--ro", "/proc"), server_rules)
        self.assertIn(("--rw", "/run/venus-sock"), server_rules)
        self.assertIn(("--rw", "/run/venus-cache"), server_rules)
        self.assertFalse([r for r in server_rules if str(self.home) in r[1]],
                         f"the server may reach the home folder: {server_rules}")

        # The render server is ended with the launch, however it ends.
        time.sleep(0.5)
        self.assertEqual(self.venus_servers(), [])

    def test_virtualized_gpu_render_server_blocks_host_sockets_and_home(self):
        # Verify empirically with real bwrap and real sandbox-landlock that a
        # compromised render server cannot connect to a host Unix socket or
        # stat/chmod files in $HOME.
        bindir = self.venus_stub()
        self.recorded_args("--virtual-gpu")
        sb = json.loads((self.base / "bin/server-bwrap.log").read_text().splitlines()[0])
        sb_options = sb[:sb.index("--")]

        # A host Unix socket and a secret file in $HOME that must be unreachable.
        host_sock = self.runtime / "bus"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(host_sock))
        srv.listen(1)
        self.addCleanup(srv.close)
        secret = self.home / "secret"
        secret.write_text("top-secret")
        secret.chmod(0o600)

        # 1. Real sandbox-landlock with --unix-connect-where-writable blocks
        # connecting to an unallowed host Unix socket even on a shared rootfs.
        ll = subprocess.run(
            [str(repo_path("sandbox-landlock")), "--require", "fs,scope",
             "--unix-connect-where-writable", "--ls", "/", "--ro", "/usr",
             "--ro", "/etc", "--", sys.executable, "-c",
             "import errno, socket, sys\n"
             "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
             "try:\n"
             "    s.connect(sys.argv[1])\n"
             "    sys.exit(99)\n"
             "except OSError as e:\n"
             "    sys.exit(0 if e.errno in (errno.EACCES, errno.ENOENT) else 98)\n",
             str(host_sock)],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(ll.returncode, 0, ll.stderr)

        # 2. Real bwrap with the render server's minimal rootfs (dropping
        # --proc/--unshare-pid/--unshare-all where rootless containers disallow
        # mounting a fresh /proc, while keeping every filesystem mount intact)
        # makes both $HOME and host sockets absent (ENOENT) so stat/chmod fail.
        bwrap_opts = []
        i = 0
        while i < len(sb_options):
            tok = sb_options[i]
            if tok in ("--proc", "--seccomp"):
                i += 2
            elif tok in ("--unshare-all", "--unshare-user", "--disable-userns",
                         "--die-with-parent", "--new-session"):
                i += 1
            elif tok == "--bind" and sb_options[i + 2] == "/run/venus-sock":
                # VENUS_SOCK_DIR was cleaned up after launch; recreate for check.
                Path(sb_options[i + 1]).mkdir(parents=True, exist_ok=True)
                bwrap_opts.extend(sb_options[i:i + 3])
                i += 3
            else:
                bwrap_opts.append(tok)
                i += 1
        bw = subprocess.run(
            ["bwrap", *bwrap_opts, "--", sys.executable, "-c",
             "import errno, os, socket, sys\n"
             "secret, sock_path = sys.argv[1], sys.argv[2]\n"
             "for fn in (lambda: os.stat(secret), lambda: os.chmod(secret, 0o777)):\n"
             "    try:\n"
             "        fn()\n"
             "        sys.exit(90)\n"
             "    except FileNotFoundError:\n"
             "        pass\n"
             "s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
             "try:\n"
             "    s.connect(sock_path)\n"
             "    sys.exit(91)\n"
             "except FileNotFoundError:\n"
             "    pass\n",
             str(secret), str(host_sock)],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(bw.returncode, 0, bw.stderr)
        self.assertEqual(secret.stat().st_mode & 0o777, 0o600)

    def test_virtualized_gpu_separate_uid_grants_only_sandbox_uid_acl(self):
        # Under SANDBOX_SEPARATE_UID=1, server.py must grant ACL access to this
        # sandbox's own subordinate UID (u:<SB_UID>:rw) with setfacl -P, never
        # to the shared clients group (g:<SB_CLIENTS>:rw), and fail closed if
        # chmod or setfacl fails or the socket path is not a socket.
        bindir = self.venus_stub()
        if self.sandbox_game == repo_path("sandbox-game"):
            scripts = self.base / "venus-uid-scripts"
            scripts.mkdir(exist_ok=True)
            for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                         "sandbox-landlock", "sandbox-attach"):
                shutil.copy2(repo_path(name), scripts / name)
            (scripts / "virtual-gpu").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            self.sandbox_game = scripts / "sandbox-game"
        uid_helper = self.sandbox_game.parent / "sandbox-uid"
        uid_helper.write_text(
            '#!/usr/bin/python3\n'
            'import os, sys\n'
            'if sys.argv[1] == "ids":\n'
            '    print("150007 199999")\n'
            'elif sys.argv[1] == "launch":\n'
            '    cmd = sys.argv[sys.argv.index("--") + 1:]\n'
            '    os.execvp(cmd[0], cmd)\n')
        uid_helper.chmod(0o755)
        acl_log = self.base / "setfacl.log"
        setfacl = bindir / "setfacl"
        setfacl.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$*" >> {str(acl_log)!r}\nexit 0\n')
        setfacl.chmod(0o755)
        self.env["SANDBOX_SEPARATE_UID"] = "1"
        self.addCleanup(self.env.pop, "SANDBOX_SEPARATE_UID", None)
        self.recorded_args("--virtual-gpu", "--headless")
        lines = acl_log.read_text().splitlines()
        venus_acls = [line for line in lines if "venus.sock" in line]
        self.assertEqual(len(venus_acls), 1, lines)
        self.assertIn("-P -m u:150007:rw --", venus_acls[0])
        self.assertNotIn("199999", venus_acls[0])

        # Failing setfacl must abort the launch rather than proceed.
        setfacl.write_text("#!/bin/sh\nexit 1\n")
        setfacl.chmod(0o755)
        res = self.cli("--virtual-gpu", "--headless", self.game, "/bin/true", check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("could not let the sandbox's uid connect", res.stderr)

    def test_virtualized_gpu_hashed_dir_does_not_collide_with_literal_hex_name(self):
        # A long sandbox name hashes to h-<16hex>, while a short sandbox named
        # after that exact 16-hex string uses n-<16hex>, so the two never collide.
        import hashlib
        self.venus_stub()
        long_name = "g" * 90
        hex_name = hashlib.sha256(long_name.encode()).hexdigest()[:16]
        dest = "/run/sandbox-venus/venus.sock"
        def host_sock_for(name):
            args = self.recorded_args("--virtual-gpu", "--headless", "--name", name)
            triples = list(zip(args, args[1:], args[2:]))
            return next(b for a, b, c in triples if a == "--ro-bind" and c == dest)
        long_sock = Path(host_sock_for(long_name))
        hex_sock = Path(host_sock_for(hex_name))
        self.assertNotEqual(long_sock.parent.parent, hex_sock.parent.parent)
        self.assertTrue(long_sock.parent.parent.name.startswith("h-"))
        self.assertTrue(hex_sock.parent.parent.name.startswith("n-"))

    def test_virtualized_gpu_split_display_leaves_presentation_to_the_runner(self):
        # Split display's own Xwayland has no glamor and so no DRI3 (see the
        # Venus section): an X11 Vulkan client cannot present dma-bufs there.
        # The runner's X11 driver picks Mesa's software WSI for its own
        # processes; set for the game's domain, it would take the Wayland
        # game off dma-bufs too. --env still sets it for the whole game.
        self.venus_stub()
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        options = ("--virtual-gpu", "--wayland-x11", "--proton=" + str(proton))
        args = self.recorded_args(*options)
        self.assertFalse([a for a in args if "MESA_VK_WSI_DEBUG" in a],
                         "the sandbox chose a WSI for the whole game")
        over = self.recorded_args(*options, "--env=MESA_VK_WSI_DEBUG=sw")
        self.assertEqual(self.env_values(over, "MESA_VK_WSI_DEBUG"), ["sw"])
        # User --env must not reach gamescope in the outer domain.
        gs_end = over.index("--", over.index("gamescope"))
        self.assertFalse([a for a in over[:gs_end] if "MESA_VK_WSI_DEBUG" in a],
                         f"MESA_VK_WSI_DEBUG leaked to gamescope: {over[:gs_end]}")

    def test_virtualized_gpu_user_env_stays_in_inner_domain_and_merges_vn_debug(self):
        # In two-domain launches (default gamescope and --wayland-x11), user
        # --env variables must never appear before gamescope/satellite (which
        # hold direct GPU/Wayland access), and must appear after VENUS_ENV in
        # the inner env with VN_DEBUG preserving vtest.
        bindir = self.venus_stub()
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        for mode in (("--virtual-gpu",),
                     ("--virtual-gpu", "--wayland-x11", "--proton=" + str(proton))):
            with self.subTest(mode=mode):
                args = self.recorded_args(
                    *mode,
                    "--env=LD_PRELOAD=/game/x.so",
                    "--env=MESA_VK_WSI_DEBUG=sw",
                    "--env=VN_DEBUG=mem_budget")
                gs = args.index("gamescope")
                game_at = args.index("--", gs) + 1
                inner = args.index("/run/sandbox-landlock", gs)
                outer, game = args[:game_at], args[game_at:inner]
                for key in ("LD_PRELOAD", "MESA_VK_WSI_DEBUG", "VN_DEBUG",
                            "VK_DRIVER_FILES", "VTEST_SOCKET_NAME"):
                    self.assertFalse(
                        [a for a in outer if a == key or a.startswith(key + "=")],
                        f"{key} leaked into outer display domain: {outer}")
                self.assertIn("LD_PRELOAD=/game/x.so", game)
                self.assertIn("MESA_VK_WSI_DEBUG=sw", game)
                self.assertEqual(self.env_values(args, "VN_DEBUG")[-1], "vtest,mem_budget")
                self.assertGreater(game.index("VN_DEBUG=vtest,mem_budget"),
                                   game.index("VN_DEBUG=vtest"))

        # Single-domain --wayland mode also merges vtest into VN_DEBUG.
        wl = self.recorded_args("--virtual-gpu", "--wayland", "--env=VN_DEBUG=mem_budget")
        self.assertEqual(self.env_values(wl, "VN_DEBUG"), ["vtest", "vtest,mem_budget"])

        # Under MHUD_VIA_APP=1, only MANGOHUD_CONFIG is forwarded to GS_CMD;
        # loader variables stay strictly in the inner domain.
        mangoapp = bindir / "mangoapp"
        mangoapp.write_text("#!/bin/sh\nexit 0\n")
        mangoapp.chmod(0o755)
        mh = self.recorded_args("--virtual-gpu", "--mangohud",
                                "--env=MANGOHUD_CONFIG=fps_limit=60",
                                "--env=LD_PRELOAD=/game/evil.so")
        gs = mh.index("gamescope")
        game_at = mh.index("--", gs) + 1
        outer_cmd = mh[mh.index("/run/sandbox-landlock"):game_at]
        self.assertIn("MANGOHUD_CONFIG=fps_limit=60", outer_cmd)
        self.assertFalse([a for a in mh[:game_at] if "LD_PRELOAD" in a])
        self.assertEqual(self.env_values(mh, "LD_PRELOAD"), ["/game/evil.so"])

    def test_virtualized_gpu_satellite_strips_gpu_nodes_and_wraps_xwayland(self):
        # Under --virtual-gpu --wayland-x11 --x11-backend=satellite, neither
        # xwayland-satellite nor Xwayland -shm needs GPU nodes, so render and
        # NVIDIA nodes must be stripped from bwrap and Landlock, while
        # xwayland-no-glamor binds over /run/sandbox-x11-bin/Xwayland after
        # SATELLITE_ARGS.
        bindir = self.venus_stub()
        sat = bindir / "xwayland-satellite"
        sat.write_text("#!/bin/sh\nexit 99\n")
        sat.chmod(0o755)
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        args = self.recorded_args("--virtual-gpu", "--wayland-x11",
                                  "--x11-backend=satellite", "--proton=" + str(proton))
        self.assertFalse(
            [a for a in args if a.startswith(("/dev/dri/renderD", "/dev/nvidia"))],
            f"GPU device nodes leaked into satellite sandbox: {args}")
        triples = list(zip(args, args[1:], args[2:]))
        xw_binds = [i for i, t in enumerate(triples)
                    if t[0] == "--ro-bind" and t[2] == "/run/sandbox-x11-bin/Xwayland"]
        self.assertGreaterEqual(len(xw_binds), 2)
        self.assertEqual(
            triples[xw_binds[-1]][1],
            str(self.no_glamor))

    def test_virtualized_gpu_dri3_filter_in_split_display(self):
        # SANDBOX_GPU_DRI3=1 keeps glamor in split display's Xwayland, behind
        # the filter: the render nodes stay in the outer domain alone, also
        # under satellite, and so does the folder of the filter's socket.
        bindir = self.venus_stub()
        name = "virtual-gpu/xwayland-dri3-filter"
        dri3 = self.no_glamor.parent / "xwayland-dri3-filter"
        if not dri3.exists():
            shutil.copy2(ROOT / name, dri3)
        sat = bindir / "xwayland-satellite"
        sat.write_text("#!/bin/sh\nexit 99\n")
        sat.chmod(0o755)
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        split = ("--virtual-gpu", "--wayland-x11", "--proton=" + str(proton))
        self.env["SANDBOX_GPU_DRI3"] = "1"
        self.addCleanup(self.env.pop, "SANDBOX_GPU_DRI3", None)
        nodes = [str(n) for n in Path("/dev").glob("dri/renderD*")]
        for backend, target in (("gamescope", "/usr/bin/Xwayland"),
                                ("satellite", "/run/sandbox-x11-bin/Xwayland")):
            with self.subTest(backend=backend):
                args = self.recorded_args(*split, "--x11-backend=" + backend)
                binds = [b for a, b, c in zip(args, args[1:], args[2:])
                         if a == "--ro-bind" and c == target]
                self.assertEqual(binds[-1], str(dri3))
                self.assertIn(("--dir", "/run/sandbox-x11"), list(zip(args, args[1:])))
                outer, inner = [args[i + 1:args.index("--", i)] for i, a in enumerate(args)
                                if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"]]
                self.assertIn("/run/sandbox-x11", outer)
                self.assertNotIn("/run/sandbox-x11", inner)
                # What keeps the game off Xwayland's socket is not optional.
                self.assertIn(("--require", "unix"), list(zip(inner, inner[1:])))
                self.assertIn("--unix-connect-where-writable", inner)
                for node in nodes:
                    self.assertIn(node, outer)
                    self.assertNotIn(node, inner)
        # The saved choice wins over the variable, both ways.
        self.save_prefs("dri3-prefs", "gpu_dri3=0\n")
        self.assertNotIn(str(dri3), self.recorded_args(*split, "--name=dri3-prefs"))
        del self.env["SANDBOX_GPU_DRI3"]
        self.assertNotIn(str(dri3), self.recorded_args(*split))
        self.save_prefs("dri3-prefs", "gpu_dri3=1\n")
        self.assertIn(str(dri3), self.recorded_args(*split, "--name=dri3-prefs"))
        self.env["SANDBOX_GPU_DRI3"] = "1"
        # Everywhere else it changes nothing.
        args = self.recorded_args("--virtual-gpu")
        self.assertIn(str(self.no_glamor), args)
        self.assertNotIn(str(dri3), args)
        self.assertNotIn(str(dri3), self.recorded_args(*split[1:]))
        self.env["SANDBOX_GPU_DRI3"] = "yes"
        result = self.cli("--virtual-gpu", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid SANDBOX_GPU_DRI3", result.stderr)

    def test_dri3_filter_needs_landlocks_unix_socket_right(self):
        # On a kernel without it, the game could connect to Xwayland's own
        # socket: the launch is refused, and only where the filter is used.
        self.venus_stub()
        scripts = self.base / "old-kernel/src"      # by this name it finds its helpers
        shutil.copytree(self.sandbox_game.parent, scripts)
        landlock = scripts / repo_path("sandbox-landlock").relative_to(
            repo_path("sandbox-game").parent)
        if not landlock.exists():
            landlock = scripts / "sandbox-landlock"
        source = landlock.read_text()
        probe = "    has_unix = fd >= 0\n"
        self.assertEqual(source.count(probe), 1)
        landlock.write_text(source.replace(probe, "    has_unix = False\n"))
        self.sandbox_game = scripts / "sandbox-game"
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        self.env["SANDBOX_GPU_DRI3"] = "1"
        self.addCleanup(self.env.pop, "SANDBOX_GPU_DRI3", None)
        result = self.cli("--virtual-gpu", "--wayland-x11", "--proton=" + str(proton),
                          self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SANDBOX_GPU_DRI3=1) need Landlock", result.stderr)
        self.assertNotIn("DRI3", self.cli("--virtual-gpu", self.game, "/bin/true",
                                          check=False).stderr)

    def test_xwayland_no_glamor_strips_glamor_and_passes_shm(self):
        # virtual-gpu/xwayland-no-glamor must strip any -glamor <arg> and
        # -eglstream flags and append -shm (portable across Xwayland 1.16..25+).
        stub = self.base / "xwayland-real"
        out = self.base / "xw-args.json"
        stub.write_text(
            '#!/usr/bin/python3\n'
            'import json, sys\n'
            f'open({str(out)!r}, "w").write(json.dumps(sys.argv[1:]))\n')
        stub.chmod(0o755)
        res = subprocess.run(
            ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
             "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
             "--ro-bind", str(stub), "/run/xwayland-real",
             "--ro-bind", str(ROOT / "virtual-gpu/xwayland-no-glamor"), "/run/xw-wrap",
             "--bind", str(self.base), str(self.base),
             "--", "/run/xw-wrap", ":0", "-glamor", "gl", "-eglstream",
             "-listenfd", "5", "with space"],
            capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(out.read_text()),
                         [":0", "-listenfd", "5", "with space", "-shm"])

    def test_xwayland_no_glamor_preloads_what_the_launcher_names(self):
        stub = self.base / "xwayland-real"
        stub.write_text('#!/bin/sh\necho "${LD_PRELOAD-none} ${SANDBOX_XWAYLAND_PRELOAD-none}"\n')
        stub.chmod(0o755)
        def preloaded(**env):
            return subprocess.run(
                ["bwrap", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                 "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
                 "--ro-bind", str(stub), "/run/xwayland-real",
                 "--ro-bind", str(ROOT / "virtual-gpu/xwayland-no-glamor"), "/run/xw-wrap",
                 "--", "/run/xw-wrap", ":0"],
                env={"PATH": os.environ["PATH"], **env},
                capture_output=True, text=True, timeout=15, check=True).stdout.strip()
        self.assertEqual(preloaded(), "none none")
        self.assertEqual(preloaded(SANDBOX_XWAYLAND_PRELOAD="/run/p.so"), "/run/p.so none")

    def test_virtualized_gpu_fails_fast_on_old_landlock_and_deduplicates_require(self):
        # On Landlock ABI < 6, --virtual-gpu must fail before creating
        # venus-cache or starting virgl_test_server.
        bindir = self.venus_stub()
        if self.sandbox_game == repo_path("sandbox-game"):
            scripts = self.base / "venus-ll-scripts"
            scripts.mkdir(exist_ok=True)
            for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                         "sandbox-attach", "sandbox-uid"):
                shutil.copy2(repo_path(name), scripts / name)
            (scripts / "virtual-gpu").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            self.sandbox_game = scripts / "sandbox-game"
        ll_stub = self.sandbox_game.parent / "sandbox-landlock"
        ll_stub.write_text('#!/usr/bin/python3\nprint(5)\n')
        ll_stub.chmod(0o755)
        res = self.cli("--virtual-gpu", "--headless", self.game, "/bin/true", check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Landlock ABI 6", res.stderr)
        self.assertFalse((self.home / "game-sandboxes/game/venus-cache").exists())
        self.assertEqual(self.venus_servers(), [])

        # Restore real sandbox-landlock and verify --require landlock,scoped
        # does not produce duplicate fs,scope,fs,scope.
        shutil.copy2(repo_path("sandbox-landlock"), ll_stub)
        args = self.recorded_args("--virtual-gpu", "--require", "landlock,scoped", "--headless")
        req_vals = [args[i + 1] for i, a in enumerate(args) if a == "--require"]
        self.assertEqual(req_vals, ["fs,scope"])

    def test_helper_does_not_resolve_slash_names_from_cwd(self):
        # helper virtual-gpu/xwayland-no-glamor must never fall through to
        # command -v, which resolves slash-containing names relative to CWD.
        bindir = self.venus_stub()
        scripts = self.base / "no-vg-scripts"
        scripts.mkdir(exist_ok=True)
        for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock"):
            shutil.copy2(repo_path(name), scripts / name)
        icd = scripts / "virtio_icd.json"
        icd.write_text("{}\n")
        src = (repo_path("sandbox-game")).read_text()
        old = 'VIRTIO_ICD="/usr/share/vulkan/icd.d/virtio_icd.$(uname -m).json"'
        sg = scripts / "sandbox-game"
        sg.write_text(src.replace(old, f'VIRTIO_ICD="{icd}"', 1))
        sg.chmod(0o755)
        self.sandbox_game = sg

        evil_cwd = self.base / "untrusted-cwd"
        (evil_cwd / "virtual-gpu").mkdir(parents=True)
        evil = evil_cwd / "virtual-gpu/xwayland-no-glamor"
        evil.write_text("#!/bin/sh\necho PWNED\n")
        evil.chmod(0o755)

        gs = bindir / "gamescope"
        gs.write_text("#!/bin/sh\nexit 99\n")
        gs.chmod(0o755)
        if not (self.runtime / "wayland-0").exists():
            sock = socket.socket(socket.AF_UNIX)
            sock.bind(str(self.runtime / "wayland-0"))
            self.addCleanup(sock.close)
        self.env["WAYLAND_DISPLAY"] = "wayland-0"

        chk = self.cli("--check", cwd=evil_cwd, check=False)
        venus_line = next(l for l in chk.stdout.splitlines() if " venus " in l)
        self.assertIn("unavailable", venus_line)

        res = self.cli("--virtual-gpu", self.game, "/bin/true", check=False, cwd=evil_cwd)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("xwayland-no-glamor", res.stderr)
        # D-06: refused launch must not leave an empty venus-cache behind.
        self.assertFalse((self.home / "game-sandboxes/game/venus-cache").exists())

    def test_check_reports_venus_ok_and_specific_missing_prerequisites(self):
        # sandbox-game --check marks venus 'ok' when all prerequisites are
        # present, and '--' listing only the missing ones otherwise.
        bindir = self.venus_stub()
        if self.sandbox_game == repo_path("sandbox-game"):
            scripts = self.base / "venus-check-scripts"
            scripts.mkdir(exist_ok=True)
            for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock"):
                shutil.copy2(repo_path(name), scripts / name)
            (scripts / "virtual-gpu").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            icd = scripts / "virtio_icd.json"
            icd.write_text("{}\n")
            src = (repo_path("sandbox-game")).read_text()
            old = 'VIRTIO_ICD="/usr/share/vulkan/icd.d/virtio_icd.$(uname -m).json"'
            sg = scripts / "sandbox-game"
            sg.write_text(src.replace(old, f'VIRTIO_ICD="{icd}"', 1))
            sg.chmod(0o755)
            self.sandbox_game = sg
            self.virtio_icd = str(icd)

        def venus_line():
            res = self.cli("--check", check=False)
            return next(l for l in res.stdout.splitlines() if " venus " in l)

        ok_line = venus_line()
        self.assertTrue(ok_line.lstrip().startswith("ok "), ok_line)
        self.assertIn("--virtual-gpu possible", ok_line)

        # Remove only the ICD: only libvulkan_virtio should be named.
        Path(self.virtio_icd).unlink()
        no_icd = venus_line()
        self.assertTrue(no_icd.lstrip().startswith("-- "), no_icd)
        self.assertIn("libvulkan_virtio", no_icd)
        self.assertNotIn("virglrenderer-test-server", no_icd)
        self.assertNotIn("Landlock ABI 6", no_icd)
        self.assertNotIn("Xwayland wrapper", no_icd)

        # Restore ICD, remove virgl_test_server: only virglrenderer-test-server named.
        Path(self.virtio_icd).write_text("{}\n")
        (bindir / "virgl_test_server").unlink()
        system = self.base / "system-bin"                     # /usr/bin without it
        system.mkdir()
        for program in Path("/usr/bin").iterdir():
            if program.name != "virgl_test_server":
                (system / program.name).symlink_to(program)
        self.env["PATH"] = f"{bindir}:{system}"
        no_srv = venus_line()
        self.assertIn("virglrenderer-test-server", no_srv)
        self.assertNotIn("libvulkan_virtio", no_srv)

    def test_virtualized_gpu_launch_emits_no_unconditional_note_line(self):
        # The 32-bit info line must not carry 'sandbox-game: note:' so Nautilus
        # does not pop a notification on every clean --virtual-gpu launch.
        bindir = self.venus_stub()
        recorder = bindir / "bwrap"
        recorder.write_text(RECORDING_BWRAP)
        recorder.chmod(0o755)
        res = self.cli("--virtual-gpu", "--headless", self.game, "/bin/true")
        self.assertNotIn("sandbox-game: note: 32-bit programs", res.stderr)
        self.assertIn("sandbox-game: 32-bit programs get no GPU this way", res.stderr)

    def test_virtualized_gpu_single_domain_keeps_the_nodes_out(self):
        # Without a private display server there is no domain to keep the
        # nodes for: they are not bound at all, so not even a slip in the
        # game's Landlock rules can reach one. The socket and its variables
        # are the whole GPU access.
        self.venus_stub()
        args = self.recorded_args("--virtual-gpu", "--wayland")
        nodes = [*Path("/dev").glob("dri/renderD*"), *Path("/dev").glob("nvidia*")]
        for node in nodes:
            self.assertNotIn(str(node), args)
        triples = list(zip(args, args[1:], args[2:]))
        self.assertIn(("--setenv", "VK_DRIVER_FILES", self.virtio_icd), triples)
        self.assertIn(("--setenv", "VTEST_SOCKET_NAME", "/run/sandbox-venus/venus.sock"), triples)
        # A Wayland game keeps its dma-buf path.
        self.assertFalse([a for a in args if "MESA_VK_WSI_DEBUG" in a],
                         "the sandbox chose a WSI for the game")

    def test_virtualized_gpu_render_node_separation_with_synthetic_devices(self):
        # Even on containers/VMs without real /dev/dri/renderD* nodes, verify
        # that gamescope keeps render nodes in the outer Landlock domain only,
        # while --wayland and --x11-backend=satellite strip them from bwrap.
        bindir = self.venus_stub()
        scripts = self.base / "venus-synth-dev"
        scripts.mkdir(exist_ok=True)
        for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock",
                     "sandbox-attach", "sandbox-uid"):
            shutil.copy2(repo_path(name), scripts / name)
        (scripts / "virtual-gpu").mkdir(exist_ok=True)
        shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                     scripts / "virtual-gpu/xwayland-no-glamor")
        icd = scripts / "virtio_icd.json"
        icd.write_text("{}\n")
        src = (repo_path("sandbox-game")).read_text()
        old_icd = 'VIRTIO_ICD="/usr/share/vulkan/icd.d/virtio_icd.$(uname -m).json"'
        old_dev = 'for device in /dev/dri/renderD*; do\n            [ ! -c "$device" ] || DEVICE_ARGS+=( --dev-bind "$device" "$device" )\n        done'
        self.assertIn(old_icd, src)
        self.assertIn(old_dev, src)
        src = src.replace(old_icd, f'VIRTIO_ICD="{icd}"', 1)
        src = src.replace(old_dev, 'DEVICE_ARGS+=( --dev-bind /dev/dri/renderD128 /dev/dri/renderD128 )', 1)
        sg = scripts / "sandbox-game"
        sg.write_text(src)
        sg.chmod(0o755)
        self.sandbox_game = sg

        def parse_rules(args, start):
            tokens = args[start + 1:args.index("--", start)]
            out, i = [], 0
            while i < len(tokens):
                if tokens[i] in ("--unix-connect-where-writable", "--no-abstract-scope",
                                 "--gamescope-on-demand"):
                    out.append((tokens[i], ""))
                    i += 1
                else:
                    out.append((tokens[i], tokens[i + 1]))
                    i += 2
            return out

        gs_args = self.recorded_args("--virtual-gpu")
        layers = [i for i, a in enumerate(gs_args)
                  if a == "/run/sandbox-landlock" and gs_args[i + 1:i + 2] == ["--ls"]]
        self.assertEqual(len(layers), 2)
        self.assertIn(("--rw", "/dev/dri/renderD128"), parse_rules(gs_args, layers[0]))
        self.assertNotIn(("--rw", "/dev/dri/renderD128"), parse_rules(gs_args, layers[1]))

        wl_args = self.recorded_args("--virtual-gpu", "--wayland")
        self.assertNotIn("/dev/dri/renderD128", wl_args)

        sat = bindir / "xwayland-satellite"
        sat.write_text("#!/bin/sh\nexit 99\n")
        sat.chmod(0o755)
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        sat_args = self.recorded_args("--virtual-gpu", "--wayland-x11",
                                      "--x11-backend=satellite", "--proton=" + str(proton))
        self.assertNotIn("/dev/dri/renderD128", sat_args)

    def test_systemd_backend_says_what_draws_without_render_node_copies(self):
        # Without the administrator's copies the game draws on the CPU; with
        # the virtualized GPU it has no use for them, only gamescope does.
        self.venus_stub()
        scripts = self.base / "no-copies"
        scripts.mkdir()
        for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock", "sandbox-attach"):
            shutil.copy2(repo_path(name), scripts / name)
        (scripts / "virtual-gpu").mkdir()
        shutil.copy2(self.no_glamor, scripts / "virtual-gpu/xwayland-no-glamor")
        (scripts / "sandbox-uid").write_text(
            '#!/usr/bin/python3\n'
            'import os, sys\n'
            'if sys.argv[1] == "managed-launch":\n'
            '    command = sys.argv[sys.argv.index("--") + 1:]\n'
            '    os.execvp(command[0], command)\n')
        (scripts / "sandbox-uid").chmod(0o755)
        source = repo_path("sandbox-game").read_text()
        for old, new in (
                ('VIRTIO_ICD="/usr/share/vulkan/icd.d/virtio_icd.$(uname -m).json"',
                 f'VIRTIO_ICD="{self.virtio_icd}"'),
                ('for device in /dev/dri/renderD*; do\n            [ ! -c "$device" ] || '
                 'DEVICE_ARGS+=( --dev-bind "$device" "$device" )\n        done',
                 'DEVICE_ARGS+=( --dev-bind /dev/dri/renderD128 /dev/dri/renderD128 )'),
                ('RENDER_COPIES="/run/sandboxgame/render/$(id -u)"',
                 f'RENDER_COPIES="{self.base}/no-render-copies"')):
            self.assertEqual(source.count(old), 1, old)
            source = source.replace(old, new)
        self.sandbox_game = scripts / "sandbox-game"
        self.sandbox_game.write_text(source)
        self.sandbox_game.chmod(0o755)
        self.recorded_args()                # its stand-ins for bwrap and gamescope
        self.env["SANDBOX_SEPARATE_UID"] = "systemd"
        self.addCleanup(self.env.pop, "SANDBOX_SEPARATE_UID", None)
        for options, drawing in (((), "the game draws"),
                                 (("--virtual-gpu",), "the private display server draws"),
                                 (("--virtual-gpu", "--wayland"), None)):
            with self.subTest(options=options):
                result = self.cli(*options, self.game, "/bin/true")
                self.assertNotIn("/dev/dri/renderD128", json.loads(result.stdout))
                if drawing:
                    self.assertIn(f"so {drawing} without the GPU", result.stderr)
                else:
                    self.assertNotIn("without the GPU", result.stderr)

    def running_uid(self, *command):
        """The host uid of the one process whose command line is COMMAND, once
        there is one: a script may still be on its way to it."""
        deadline = time.monotonic() + 5
        while True:
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    if cmdline(p) == list(command):
                        return p.stat().st_uid
                except OSError:
                    continue
            if time.monotonic() > deadline:
                self.fail(f"no process {command}")
            time.sleep(0.05)

    def bwrap_stand_in(self, bindir):
        """A bwrap that says "ready" and its pid where the sandbox's would
        start, and then sleeps: unlike bwrap, it never ends with its parent
        by itself. The render server's is the real one. Returns the command
        it becomes."""
        length = f"30.{os.getpid()}"
        bwrap = bindir / "bwrap"
        bwrap.write_text(
            '#!/bin/sh\n'
            'case " $* " in\n'
            '    *" /run/venus-sock "*) ;;\n'
            f'    *" --die-with-parent "*) echo ready $$; exec /usr/bin/sleep {length} ;;\n'
            'esac\n'
            'exec /usr/bin/bwrap "$@"\n')
        bwrap.chmod(0o755)
        return "/usr/bin/sleep", length

    def start_launch(self, name, *options):
        proc = subprocess.Popen(
            [str(self.sandbox_game), "--headless", "--name", name, *options,
             str(self.game), "/bin/true"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        return proc

    def assert_gone(self, pid):
        deadline = time.monotonic() + 8
        while cmdline(Path(f"/proc/{pid}")) and time.monotonic() < deadline:
            time.sleep(0.05)
        left = cmdline(Path(f"/proc/{pid}"))
        if left:
            os.kill(pid, signal.SIGKILL)
        self.assertEqual(left, [], "it outlived its parent")

    def test_sandbox_ends_with_a_parent_killed_before_bwrap_starts(self):
        # bwrap's --die-with-parent takes a parent that is already gone for
        # the one to stay with, and a change to the sandbox's own uid clears a
        # parent-death signal set before it.
        command = self.bwrap_stand_in(self.venus_stub())
        for victim, options in (("launcher", ()), ("wrapper", ("--virtual-gpu",))):
            with self.subTest(victim=victim):
                proc = self.start_launch(victim, *options)
                said = proc.stdout.readline().split()
                self.assertEqual(said[:1], ["ready"])
                deadline = time.monotonic() + 5
                while cmdline(Path("/proc") / said[1]) != list(command) \
                        and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(self.running_uid(*command) == os.getuid(),
                                 self.env.get("SANDBOX_SEPARATE_UID", "0") == "0")
                if victim == "launcher":
                    proc.kill()
                    proc.wait(timeout=10)
                else:
                    # Its folder is named after the sandbox, or a hash of that
                    # where the runtime folder's path is long.
                    wrappers = list((self.runtime / "sandbox-venus").glob("*/server.py"))
                    self.assertEqual(len(wrappers), 1)
                    pids = [int(p.name) for p in Path("/proc").glob("[0-9]*")
                            if str(wrappers[0]) in cmdline(p)[:3]]
                    self.assertEqual(len(pids), 1)
                    os.kill(pids[0], signal.SIGKILL)
                self.assert_gone(int(said[1]))

    def test_no_sandbox_starts_for_a_launcher_killed_before_it(self):
        # Killed while systemd-run still makes the scope: what it then starts
        # has another parent from the beginning, and must not settle for it.
        bindir = self.venus_stub()
        self.bwrap_stand_in(bindir)
        systemd_run = bindir / "systemd-run"
        systemd_run.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = --help ]; then echo "--expand-environment=BOOL"; exit 0; fi\n'
            'case " $* " in *" --unit "*)\n'
            '    echo "scope $$"\n'
            '    while [ -d "/proc/$PPID" ]; do sleep 0.02; done ;;\n'
            'esac\n'
            'while [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
        systemd_run.chmod(0o755)
        for name, options in (("plain", ()), ("venus", ("--virtual-gpu",))):
            with self.subTest(name=name):
                proc = self.start_launch(name, *options)
                said = proc.stdout.readline().split()
                self.assertEqual(said[:1], ["scope"])
                proc.kill()
                proc.wait(timeout=10)
                self.assert_gone(int(said[1]))
                self.assertEqual(proc.stdout.read(), "", "the sandbox started")
                # Nor is anything done for it: this marks files handed over.
                self.assertFalse((self.home / "game-sandboxes" / name / ".shared").exists())

    def test_virtualized_gpu_with_discord_full(self):
        # Combining --virtual-gpu with --discord full grants inner-domain
        # --unix-connect for both /run/sandbox-venus/venus.sock and
        # $RT/discord-ipc-0 without interfering with each other.
        self.venus_stub()
        if self.sandbox_game == repo_path("sandbox-game"):
            scripts = self.base / "venus-discord-scripts"
            scripts.mkdir(exist_ok=True)
            for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                         "sandbox-landlock", "sandbox-attach", "sandbox-uid"):
                shutil.copy2(repo_path(name), scripts / name)
            (scripts / "virtual-gpu").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            self.sandbox_game = scripts / "sandbox-game"
        bridge = self.sandbox_game.parent / "sandbox-discord-bridge"
        bridge.write_text(
            '#!/usr/bin/python3\n'
            'import os, socket, sys, time\n'
            'args = sys.argv[1:]\n'
            'if "--listen" in args:\n'
            '    sock = socket.socket(socket.AF_UNIX)\n'
            '    sock.bind(args[args.index("--listen") + 1])\n'
            '    sock.listen(1)\n'
            'if "--ready-fd" in args:\n'
            '    fd = int(args[args.index("--ready-fd") + 1])\n'
            '    os.write(fd, b"ready\\n")\n'
            '    os.close(fd)\n'
            'time.sleep(60)\n')
        bridge.chmod(0o755)
        args = self.recorded_args("--virtual-gpu", "--discord", "full")
        layers = [i for i, a in enumerate(args)
                  if a == "/run/sandbox-landlock" and args[i + 1:i + 2] == ["--ls"]]
        self.assertEqual(len(layers), 2)
        inner_tokens = args[layers[1] + 1:args.index("--", layers[1])]
        inner_pairs = list(zip(inner_tokens, inner_tokens[1:]))
        self.assertIn(("--unix-connect", "/run/sandbox-venus/venus.sock"), inner_pairs)
        self.assertIn(("--unix-connect", f"{self.runtime}/discord-ipc-0"), inner_pairs)

    def gvisor_stub(self):
        """venus_stub, and a launcher beside a stand-in for gVisor's runtime."""
        self.venus_stub()
        if self.sandbox_game == repo_path("sandbox-game"):
            scripts = self.base / "gvisor-scripts"
            (scripts / "virtual-gpu").mkdir(parents=True)
            for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                         "sandbox-landlock", "sandbox-attach", "sandbox-uid"):
                shutil.copy2(repo_path(name), scripts / name)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            self.sandbox_game = scripts / "sandbox-game"
        folder = self.sandbox_game.parent / "virtual-gpu/gvisor"
        (folder / "runtime").mkdir(parents=True)
        for name in ("sandbox-gvisor", "pulse.py"):
            shutil.copy2(ROOT / "virtual-gpu/gvisor" / name, folder / name)
        runsc = folder / "runtime/runsc"
        runsc.write_text("#!/bin/sh\necho runsc version test\n")
        runsc.chmod(0o755)
        return runsc

    def gvisor_args(self, *options):
        """bwrap's options, and the options and command sandbox-gvisor gets."""
        args = self.recorded_args("--gvisor", *options)
        helper = "/run/sandbox-gvisor/sandbox-gvisor"
        at = args.index(helper, args.index(helper) + 1)
        parse = runpy.run_path(str(ROOT / "virtual-gpu/gvisor/sandbox-gvisor"))["parse"]
        return args[:at], *parse(args[at + 1:])

    def test_gvisor_starts_the_game_in_place_of_landlock(self):
        self.gvisor_stub()
        outer, options, command = self.gvisor_args()
        folder = str(self.sandbox_game.parent / "virtual-gpu/gvisor")
        triples = list(zip(outer, outer[1:], outer[2:]))
        for name in ("sandbox-gvisor", "pulse.py", "runtime"):
            self.assertIn(("--ro-bind", f"{folder}/{name}", f"/run/sandbox-gvisor/{name}"), triples)
        self.assertNotIn(("--bind", folder, folder), triples)
        self.assertEqual(outer[-2:], ["--remount-ro", "/"])
        # gVisor has to make a user namespace, and to mount a /proc of its own,
        # which the kernel refuses where parts of the outer one are covered.
        self.assertIn("--unshare-user", outer)
        self.assertNotIn("--disable-userns", outer)
        for option, _, dest in triples:
            if option.startswith("--ro-bind"):
                self.assertFalse(dest.startswith("/proc/"), dest)

        # Outside gVisor, and so under the usual filter and Landlock: gamescope.
        display = options["display"]
        self.assertEqual(display[-1], "--")
        self.assertIn("gamescope", display)
        starters = [display.index("/run/sandbox-gvisor/sandbox-seccomp"),
                    display.index("/run/sandbox-landlock"), display.index("gamescope")]
        self.assertEqual(starters, sorted(starters))
        rules = display[starters[1]:starters[2]]
        self.assertIn(("--require", "fs,scope"), list(zip(rules, rules[1:])))
        self.assertFalse([word for word in display if "sandbox-gvisor" in word
                          and not word.endswith("/sandbox-seccomp")])
        self.assertFalse([word for word in display if word.startswith(("VN_", "VTEST_", "VK_DRIVER"))])

        # The game reaches the render server, and nothing else it did not ask for.
        self.assertEqual(options["socket"], ["/run/sandbox-venus/venus.sock"])
        self.assertEqual((options["share"], options["network"], options["sound"]), ([], False, False))
        self.assertEqual(command[0], "env")
        self.assertEqual(command[-1], "/bin/true")
        for value in ("VN_DEBUG=vtest", "VTEST_SOCKET_NAME=/run/sandbox-venus/venus.sock",
                      "MESA_VK_WSI_DEBUG=sw"):
            self.assertIn(value, command)
        self.assertNotIn("/run/sandbox-landlock", command)

    def test_gvisor_has_xwayland_attach_new_buffers(self):
        # Gamescope shows old frames otherwise (see xwayland-fresh-buffers.c).
        self.gvisor_stub()
        inside = "/run/xwayland-fresh-buffers.so"
        setting = "SANDBOX_XWAYLAND_PRELOAD=" + inside
        _, options, _ = self.gvisor_args()
        self.assertNotIn(setting, options["display"])
        result = self.cli("--gvisor", self.game, "/bin/true", check=False)
        self.assertIn("the game's window flickers", result.stderr)

        preload = self.sandbox_game.parent / "virtual-gpu/gvisor/xwayland-fresh-buffers.so"
        preload.touch()
        outer, options, command = self.gvisor_args()
        self.assertIn(("--ro-bind", str(preload), inside), list(zip(outer, outer[1:], outer[2:])))
        display = options["display"][:options["display"].index("gamescope")]
        self.assertIn(setting, display)
        self.assertIn(("--ro", inside), list(zip(display, display[1:])))   # past Landlock
        self.assertNotIn(setting, command)
        self.assertNotIn("flickers", self.cli("--gvisor", self.game, "/bin/true", check=False).stderr)
        # Nothing else has it.
        self.assertNotIn(inside, " ".join(self.gvisor_args("--headless")[0]))
        self.assertNotIn(inside, " ".join(self.recorded_args("--virtual-gpu")))

    def test_gvisor_gets_what_the_launch_allows(self):
        self.gvisor_stub()
        shared = self.base / "shared"
        shared.mkdir()
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.base / "service"))
        _, options, command = self.gvisor_args(
            "--headless", "--ro", self.base / "service", "/run/service", "--ro", shared, "/tmp/shared",
            "--ro", shared, "/srv/shared", "--hosts-writable", "--env", "GAME_SETTING=a b",
            "--env", "DXVK_CONFIG=dxgi.maxFrameRate = 30", "--env", "VN_PERF=")
        self.assertEqual(options["display"], [])
        self.assertEqual(options["socket"], ["/run/sandbox-venus/venus.sock", "/run/service"])
        # /srv is there already, with the rest of the file system.
        self.assertEqual(options["share"], ["/run/sandbox-bin", "/tmp/shared"])
        self.assertIn("GAME_SETTING=a b", command)
        # --env wins, but keeps what DXVK can't do without.
        last = dict(word.split("=", 1) for word in command[1:-1] if "=" in word)
        self.assertEqual(last["VN_PERF"], "")
        self.assertEqual(last["DXVK_CONFIG"], "dxgi.syncInterval = 0; d3d9.presentInterval = 0; "
                                              "dxgi.maxFrameRate = 30")
        self.assertIn("VK_KHR_present_wait2", last["VKD3D_DISABLE_EXTENSIONS"])

    def test_gvisor_filter_follows_the_network(self):
        self.gvisor_stub()
        seccomp = self.sandbox_game.parent / "sandbox-seccomp"
        log = self.base / "seccomp-modes"
        seccomp.rename(seccomp.with_name("sandbox-seccomp-real"))
        seccomp.write_text(f'#!/bin/sh\necho "$*" >> {log}\nexec "$0-real" "$@"\n')
        seccomp.chmod(0o755)
        self.assertFalse(self.gvisor_args("--headless")[1]["network"])
        self.assertIn("--gvisor", log.read_text().splitlines())
        self.assertNotIn("--gvisor-net", log.read_text())
        pasta = self.base / "bin/pasta"
        pasta.write_text('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n')
        pasta.chmod(0o755)
        res = self.cli("--gvisor", "--headless", "--net", self.game, "/bin/true", check=False)
        self.assertIn("--gvisor-net", log.read_text().splitlines(), res.stderr)

    def test_gvisor_refuses_what_it_cannot_do(self):
        runsc = self.gvisor_stub()
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)

        def refused(*options):
            res = self.cli("--gvisor", *options, self.game, "/bin/true", check=False)
            self.assertNotEqual(res.returncode, 0, options)
            self.assertEqual(self.venus_servers(), [])
            return res.stderr
        self.assertIn("--microvm are mutually exclusive", refused("--microvm"))
        for options in (["--wayland"], ["--wayland", "--gamescope"], ["--wayland", f"--proton={proton}"],
                        ["--wayland-x11", f"--proton={proton}"]):
            self.assertIn("cannot show a game on Wayland", refused(*options))
        self.assertIn("--host-x11", refused("--host-x11"))
        self.assertIn("cannot run under Landlock", refused("--headless", "--require", "landlock"))
        self.env["SANDBOX_GPU_CARD"] = "1"
        self.assertIn("SANDBOX_GPU_CARD=1", refused("--headless"))
        del self.env["SANDBOX_GPU_CARD"]
        self.env["SANDBOX_SECCOMP_POLICY"] = "allowlist"
        self.assertIn("answers the game's calls itself", refused("--headless", "--require", "allowlist"))
        del self.env["SANDBOX_SECCOMP_POLICY"]
        self.gvisor_args("--headless", "--require", "virtual-gpu")
        runsc.unlink()
        self.assertIn("./install.sh --gvisor", refused("--headless"))

    def test_gvisor_takes_a_game_that_gets_x11_whatever_was_chosen(self):
        # Native Wayland in gamescope as the default for all games: Proton
        # runs on gamescope's Xwayland then, and the preferences show X11.
        self.gvisor_stub()
        proton = self.base / "proton"
        proton.mkdir()
        (proton / "proton").write_text("#!/bin/sh\nexit 0\n")
        (proton / "proton").chmod(0o755)
        _, options, command = self.gvisor_args("--wayland", "--gamescope", f"--proton={proton}")
        self.assertIn("gamescope", options["display"])
        self.assertNotIn("--expose-wayland", options["display"])
        self.assertFalse([word for word in command if word.startswith("WAYLAND_DISPLAY=")])
        # Godot before 4.3 has no Wayland driver.
        self.godot_windows_release("4.2.2")
        self.godot_runtime("4.2.2")
        if not (self.sandbox_game.parent / "sandbox-godot-pack").exists():
            shutil.copy2(repo_path("sandbox-godot-pack"), self.sandbox_game.parent)
        args = self.recorded_args("--gvisor", "--wayland", "--godot")
        self.assertIn("gamescope", args)
        self.assertNotIn("--expose-wayland", args)

    def test_gvisor_never_gets_the_desktop_sound_server(self):
        self.gvisor_stub()
        for name in ("pulse", "pipewire-0"):
            path = self.runtime / name
            if name == "pulse":
                path.mkdir()
                path = path / "native"
            listener = socket.socket(socket.AF_UNIX)
            self.addCleanup(listener.close)
            listener.bind(str(path))
        outer, options, _ = self.gvisor_args("--headless")
        self.assertFalse(options["sound"])
        self.assertFalse([word for word in outer if word.startswith(str(self.runtime / "p"))])
        # The playback-only one goes through the relay.
        (self.runtime / "sandbox-pulse").mkdir()
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.runtime / "sandbox-pulse/native"))
        listener.listen()
        outer, options, _ = self.gvisor_args("--headless")
        self.assertTrue(options["sound"])
        self.assertIn(str(self.runtime / "sandbox-pulse/native"), outer)

    def test_gvisor_saved_as_the_isolation(self):
        self.gvisor_stub()
        games = self.home / ".config/sandbox-game/games"
        games.mkdir(parents=True)
        (games / "game").write_text("isolation=gvisor\n")
        res = self.cli("--headless", "--print-name", self.game, check=False)
        self.assertEqual(res.stdout.strip(), "game", res.stderr)
        lib = self.sandbox_game.parent / "sandbox-game-lib"
        flags = subprocess.run(
            ["bash", "-c", '. "$1"; NAME=game; pref_flags 0; printf "%s\\n" "${FLAG[@]}"', "test", str(lib)],
            env=self.env, capture_output=True, text=True, check=True).stdout.splitlines()
        self.assertIn("--gvisor", flags)
        self.assertNotIn("--virtual-gpu", flags)
        self.recorded_args("--headless", "--gvisor")
        res = self.cli("--headless", "--virtual-gpu", self.game, "/bin/true", check=False)
        self.assertIn("this launch does not (add --gvisor)", res.stderr)

    def test_virtualized_gpu_launches_can_start_together(self):
        # Another launch makes the folder both use after this one looked.
        self.venus_stub()
        mkdir = self.base / "bin/mkdir"
        mkdir.write_text('#!/bin/sh\nfor last; do :; done\n'
                         f'[ "$last" != {self.runtime}/sandbox-venus ] || /usr/bin/mkdir "$last"\n'
                         'exec /usr/bin/mkdir "$@"\n')
        mkdir.chmod(0o755)
        self.recorded_args("--virtual-gpu", "--headless")

    def test_virtualized_gpu_socket_path_fits_sun_path(self):
        # sun_path holds 108 bytes including its NUL; a long sandbox name
        # must not make the launch fail with a path the kernel cannot take.
        self.venus_stub()
        long = "g" * 90
        args = self.recorded_args("--virtual-gpu", "--headless", "--name", long)
        dest = "/run/sandbox-venus/venus.sock"
        triples = list(zip(args, args[1:], args[2:]))
        source = next((b for a, b, c in triples if a == "--ro-bind" and c == dest), None)
        self.assertIsNotNone(source)
        self.assertLessEqual(len(source.encode()), 107)

    def test_virtualized_gpu_refuses_without_its_server(self):
        # A launch that would run without the GPU it asked for is not started
        # at all, and a server that dies at once leaves its log to say why.
        bindir = self.venus_stub(fail=True)
        # The recorder's bwrap, so the launch gets past the mounts on machines
        # whose real one cannot make overlays.
        recorder = bindir / "bwrap"
        recorder.write_text(RECORDING_BWRAP)
        recorder.chmod(0o755)
        result = self.cli("--virtual-gpu", "--headless", self.game, "/bin/true", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("the render server did not start", result.stderr)
        self.assertTrue((self.home / "game-sandboxes/game/venus-server.log").exists())
        self.assertEqual(self.venus_servers(), [])

    def test_virtualized_gpu_wrapper_releases_the_launchers_descriptors(self):
        # With --net the launcher gives its background command bwrap's info
        # pipe and go pipe, and reads the game's pid from the info pipe until
        # end-of-file. --virtual-gpu puts the render server's wrapper in
        # between: it hands those descriptors on to bwrap, but must not keep
        # copies of its own, or the launcher waits forever for an end-of-file
        # that only the wrapper could give -- the game never starts. The
        # wrapper is run here as the launcher runs it, with stubs for the
        # server, its bwrap and the game's.
        import fcntl
        import select
        wrapper = self.venus_wrapper(self.base / "wrapper")
        work = wrapper.parent
        server_bwrap = work / "server-bwrap"
        server_bwrap.write_text(
            '#!/usr/bin/python3\n'
            'import os, sys\n'
            'at = len(sys.argv) - 1 - sys.argv[::-1].index("--")\n'
            'command = sys.argv[at + 1:]\n'
            'os.execv(command[0], command)\n')
        server_bwrap.chmod(0o755)
        server = work / "virgl_test_server"
        server.write_text(
            '#!/usr/bin/python3\n'
            'import os, socket, sys, time\n'
            'path = sys.argv[sys.argv.index("--socket-path") + 1]\n'
            'open(sys.argv[0] + ".pid", "w").write(str(os.getpid()))\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(path)\n'
            'sock.listen(8)\n'
            'time.sleep(600)\n')
        server.chmod(0o755)
        # The game's bwrap: report the pid down the info descriptor as bwrap
        # does, close it, then wait for the go-ahead.
        game_bwrap = work / "game-bwrap"
        game_bwrap.write_text(
            '#!/usr/bin/python3\n'
            'import json, os\n'
            'os.write(10, json.dumps({"child-pid": os.getpid()}).encode() + b"\\n")\n'
            'os.close(10)\n'
            'os.read(11, 1)\n')
        game_bwrap.chmod(0o755)
        (work / "cache").mkdir()
        (work / "server.json").write_text(json.dumps({
            "socket": str(work / "venus.sock"),
            "server_socket": str(work / "venus.sock"),
            "server_cache": str(work / "cache"),
            "log": str(work / "venus-server.log"),
            "bwrap": str(server_bwrap),
            "bwrap_args": [],
            "server_exec": str(server),
            "acl": "", "policy": "", "rules": [], "launcher": os.getpid()}))

        info_r, info_w = os.pipe()
        go_r, go_w = os.pipe()
        for fd in (info_r, info_w, go_r, go_w):
            self.addCleanup(self.close_quietly, fd)
        # Above 10, so the shell below can move them there without colliding.
        high_w = fcntl.fcntl(info_w, fcntl.F_DUPFD_CLOEXEC, 20)
        high_r = fcntl.fcntl(go_r, fcntl.F_DUPFD_CLOEXEC, 20)
        os.close(info_w)
        os.close(go_r)
        info_w, go_r = high_w, high_r
        self.addCleanup(self.close_quietly, info_w)
        self.addCleanup(self.close_quietly, go_r)
        # Also duplicate an extra inheritable pipe fd above 65536 (when
        # RLIMIT_NOFILE permits) to verify closerange(3, 0x7fffffff) closes
        # high descriptors in both server.py and the render server.
        import resource
        soft_nofile, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        high_pipe_r = high_pipe_w = None
        if soft_nofile > 70000:
            high_pipe_r, high_pipe_w = os.pipe()
            self.addCleanup(self.close_quietly, high_pipe_r)
            self.addCleanup(self.close_quietly, high_pipe_w)
            os.dup2(high_pipe_w, 70000, inheritable=True)
            os.close(high_pipe_w)
            high_pipe_w = 70000
            self.addCleanup(self.close_quietly, high_pipe_w)

        pass_fds = (info_w, go_r, high_pipe_w) if high_pipe_w is not None else (info_w, go_r)
        proc = subprocess.Popen(
            ["/bin/bash", "-c",
             'exec 10>&"$1" 11<&"$2"\n'
             'eval "exec $1>&- $2<&-"\n'
             'shift 2\n'
             'exec "$@"\n',
             "bash", str(info_w), str(go_r),
             sys.executable, "-I", str(wrapper), str(game_bwrap)],
            pass_fds=pass_fds, env=self.env,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.end_quietly, proc)
        os.close(info_w)
        os.close(go_r)
        if high_pipe_w is not None:
            os.close(high_pipe_w)
        data, deadline = b"", time.monotonic() + 10
        while True:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([info_r], [], [], left)[0]:
                self.fail("the launcher's info pipe never reached end-of-file:"
                          " the wrapper kept its write end open")
            chunk = os.read(info_r, 4096)
            if not chunk:
                break
            data += chunk
        self.assertIn(b'"child-pid"', data)
        os.write(go_w, b"x")
        os.close(go_w)
        if high_pipe_r is not None:
            # Close game_bwrap's inherited copy by letting it exit; server.py
            # and virgl_test_server must not hold fd 70000 open.
            self.assertTrue(select.select([high_pipe_r], [], [], 5)[0],
                            "fd 70000 was not closed by server.py or the render server")
            self.assertEqual(os.read(high_pipe_r, 1), b"")
        code = proc.wait(timeout=10)
        err = proc.stderr.read().decode()
        proc.stderr.close()
        self.assertEqual(code, 0, err)
        self.assertNotIn("did not start", err)
        # The render server is ended with the launch, not left listening.
        pid = int(Path(str(server) + ".pid").read_text())
        deadline = time.monotonic() + 5
        while Path(f"/proc/{pid}").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(Path(f"/proc/{pid}").exists(),
                         "the render server outlived the wrapper")

    def _venus_wrapper_harness(self, name, server_code, game_code, log_path=None):
        """Set up a self-contained directory with server.py, server-bwrap,
        stub server, stub game-bwrap, and server.json."""
        work = self.base / name
        wrapper = self.venus_wrapper(work)
        server_bwrap = work / "server-bwrap"
        server_bwrap.write_text(
            '#!/usr/bin/python3\n'
            'import os, sys\n'
            'at = len(sys.argv) - 1 - sys.argv[::-1].index("--")\n'
            'command = sys.argv[at + 1:]\n'
            'os.execv(command[0], command)\n')
        server_bwrap.chmod(0o755)
        server = work / "virgl_test_server"
        server.write_text(server_code)
        server.chmod(0o755)
        game = work / "game-bwrap"
        game.write_text(game_code)
        game.chmod(0o755)
        (work / "cache").mkdir()
        (work / "server.json").write_text(json.dumps({
            "socket": str(work / "venus.sock"),
            "server_socket": str(work / "venus.sock"),
            "server_cache": str(work / "cache"),
            "log": str(log_path or (work / "venus-server.log")),
            "bwrap": str(server_bwrap),
            "bwrap_args": [],
            "server_exec": str(server),
            "acl": "", "policy": "", "rules": [], "launcher": os.getpid()}))
        return work, wrapper, game

    def test_virtualized_gpu_readiness_does_not_connect_to_socket(self):
        # Readiness polling must inspect the socket with lstat(S_ISSOCK)
        # instead of calling connect(), which would trigger a throwaway
        # virgl_test_server fork + virgl_render_server spawn on every launch.
        work, wrapper, game = self._venus_wrapper_harness(
            "no-connect",
            '#!/usr/bin/python3\n'
            'import select, socket, sys, time\n'
            'path = sys.argv[sys.argv.index("--socket-path") + 1]\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(path)\n'
            'sock.listen(8)\n'
            'if select.select([sock], [], [], 60)[0]:\n'
            '    open(sys.argv[0] + ".connected", "w").write("yes")\n'
            'time.sleep(60)\n',
            '#!/usr/bin/python3\n'
            'import time\n'
            'time.sleep(0.15)\n')
        res = subprocess.run([sys.executable, "-I", str(wrapper), str(game)],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((work / "virgl_test_server.connected").exists(),
                         "server.py connected to venus.sock during readiness polling")

    def test_virtualized_gpu_wrapper_child_pdeathsig_signals_and_rlimit_core(self):
        # Both forked children must restore SIGPIPE/SIGXFSZ to SIG_DFL and
        # arm PR_SET_PDEATHSIG=SIGKILL; the render server must set RLIMIT_CORE=1
        # and refuse symlinks at venus-server.log (O_NOFOLLOW).
        work, wrapper, game = self._venus_wrapper_harness(
            "child-hygiene",
            '#!/bin/sh\n'
            'grep "^SigIgn:" /proc/self/status > "$0.sigign"\n'
            'exec /usr/bin/python3 -c \'\n'
            'import ctypes, json, resource, socket, sys, time\n'
            'path = sys.argv[sys.argv.index("--socket-path") + 1]\n'
            'sig = ctypes.c_int(0)\n'
            'ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0)\n'
            'open(sys.argv[1] + ".info", "w").write(json.dumps({\n'
            '    "pdeathsig": sig.value,\n'
            '    "core": list(resource.getrlimit(resource.RLIMIT_CORE)),\n'
            '    "oom": int(open("/proc/self/oom_score_adj").read().strip()),\n'
            '}))\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(path)\n'
            'sock.listen(8)\n'
            'time.sleep(60)\n'
            '\' "$0" "$@"\n',
            '#!/bin/sh\n'
            'grep "^SigIgn:" /proc/self/status > "$0.sigign"\n'
            'exec /usr/bin/python3 -c \'\n'
            'import ctypes, json, sys\n'
            'sig = ctypes.c_int(0)\n'
            'ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0)\n'
            'open(sys.argv[1] + ".info", "w").write(json.dumps({\n'
            '    "pdeathsig": sig.value,\n'
            '    "oom": int(open("/proc/self/oom_score_adj").read().strip()),\n'
            '}))\n'
            '\' "$0"\n')
        # server-bwrap in this harness is also a Python script, which would
        # re-ignore SIGPIPE/SIGXFSZ before execing server; make it a shell stub.
        (work / "server-bwrap").write_text(
            '#!/bin/sh\n'
            'while [ "$1" != -- ]; do shift; done; shift\n'
            'while [ "$1" != -- ]; do shift; done; shift\n'
            'exec "$@"\n')
        (work / "server-bwrap").chmod(0o755)
        res = subprocess.run([sys.executable, "-I", str(wrapper), str(game)],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(res.returncode, 0, res.stderr)
        srv_info = json.loads((work / "virgl_test_server.info").read_text())
        game_info = json.loads((work / "game-bwrap.info").read_text())
        srv_sigign = int((work / "virgl_test_server.sigign").read_text().split()[1], 16)
        game_sigign = int((work / "game-bwrap.sigign").read_text().split()[1], 16)
        for info, sigign in ((srv_info, srv_sigign), (game_info, game_sigign)):
            self.assertEqual(info["pdeathsig"], signal.SIGKILL)
            self.assertEqual(sigign & (1 << (signal.SIGPIPE - 1)), 0)
            self.assertEqual(sigign & (1 << (signal.SIGXFSZ - 1)), 0)
        self.assertEqual(srv_info["core"], [1, 1])
        if srv_info["oom"] < 1000:
            self.assertEqual(game_info["oom"], min(srv_info["oom"] + 100, 1000))

        # Symlink at log path must be refused via O_NOFOLLOW without modifying target.
        target = self.base / "log-target"
        target.write_text("untouched")
        sym_log = self.base / "symlink-log"
        sym_log.symlink_to(target)
        _, wrapper2, game2 = self._venus_wrapper_harness(
            "symlink-log-test",
            '#!/usr/bin/python3\n'
            'import socket, sys, time\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(sys.argv[sys.argv.index("--socket-path") + 1])\n'
            'sock.listen(8)\n'
            'time.sleep(60)\n',
            '#!/bin/sh\nexit 0\n',
            log_path=sym_log)
        res2 = subprocess.run([sys.executable, "-I", str(wrapper2), str(game2)],
                              capture_output=True, text=True, timeout=10)
        self.assertNotEqual(res2.returncode, 0)
        self.assertEqual(target.read_text(), "untouched")

    def test_virtualized_gpu_render_server_seccomp_profile_and_log_mode(self):
        # The render server runs under its narrower 64-bit --venus allowlist
        # (blocking AF_INET and ptrace even under default denylist mode), and
        # goes on refusing under SANDBOX_SECCOMP=log, which is about the game.
        bindir = self.venus_stub()
        server = bindir / "virgl_test_server"
        server.write_text(r'''#!/usr/bin/python3
import ctypes, errno, json, socket, sys, time
path = sys.argv[sys.argv.index("--socket-path") + 1]
res = {}
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.close()
    res["af_inet"] = 0
except OSError as e:
    res["af_inet"] = e.errno
libc = ctypes.CDLL(None, use_errno=True)
if libc.syscall(101, 0, 0, 0, 0) < 0:
    res["ptrace"] = ctypes.get_errno()
else:
    res["ptrace"] = 0
print("PROBE " + json.dumps(res), flush=True)
sock = socket.socket(socket.AF_UNIX)
sock.bind(path)
sock.listen(8)
time.sleep(60)
''')
        server.chmod(0o755)
        self.env.pop("SANDBOX_SECCOMP", None)
        self.env.pop("SANDBOX_SECCOMP_POLICY", None)
        self.recorded_args("--virtual-gpu", "--headless")
        log = self.home / "game-sandboxes/game/venus-server.log"
        enforced = json.loads(next(l[6:] for l in log.read_text().splitlines()
                                   if l.startswith("PROBE ")))
        self.assertEqual(enforced["af_inet"], errno.EAFNOSUPPORT)
        self.assertEqual(enforced["ptrace"], errno.ENOSYS)

        self.env["SANDBOX_SECCOMP"] = "log"
        self.addCleanup(self.env.pop, "SANDBOX_SECCOMP", None)
        self.recorded_args("--virtual-gpu", "--headless")
        logged = json.loads(next(l[6:] for l in log.read_text().splitlines()
                                 if l.startswith("PROBE ")))
        self.assertEqual(logged, enforced)

    def test_virtualized_gpu_wrapper_reaps_children_before_signal_exit(self):
        # On SIGTERM, server.py must SIGKILL and waitpid() both children before
        # exiting so cleanup() never races terminating processes.
        work, wrapper, game = self._venus_wrapper_harness(
            "reap-on-sig",
            '#!/usr/bin/python3\n'
            'import os, signal, socket, sys, time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'open(sys.argv[0] + ".pid", "w").write(str(os.getpid()))\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(sys.argv[sys.argv.index("--socket-path") + 1])\n'
            'sock.listen(8)\n'
            'time.sleep(60)\n',
            '#!/usr/bin/python3\n'
            'import os, signal, sys, time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'open(sys.argv[0] + ".pid", "w").write(str(os.getpid()))\n'
            'time.sleep(60)\n')
        proc = subprocess.Popen([sys.executable, "-I", str(wrapper), str(game)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.addCleanup(self.end_quietly, proc)
        deadline = time.monotonic() + 5
        pids = [work / "virgl_test_server.pid", work / "game-bwrap.pid"]
        while not all(pid.exists() and pid.read_text() for pid in pids):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        srv_pid = int((work / "virgl_test_server.pid").read_text())
        game_pid = int((work / "game-bwrap.pid").read_text())
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=5)
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertFalse(Path(f"/proc/{srv_pid}").exists(),
                         "server child was not reaped before server.py exited")
        self.assertFalse(Path(f"/proc/{game_pid}").exists(),
                         "bwrap child was not reaped before server.py exited")

    def test_virtualized_gpu_wrapper_escalates_on_server_death_and_exits_nonzero(self):
        # When the render server dies mid-run: (1) a bwrap ignoring SIGTERM is
        # killed after the grace timeout; (2) a bwrap exiting 0 on SIGTERM still
        # produces a non-zero wrapper exit code; (3) no kill/killpg is sent to
        # the already-reaped server PID.
        work, wrapper, game = self._venus_wrapper_harness(
            "server-dies-ignore-term",
            '#!/usr/bin/python3\n'
            'import socket, sys, time\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(sys.argv[sys.argv.index("--socket-path") + 1])\n'
            'sock.listen(8)\n'
            'time.sleep(0.2)\n'
            'sys.exit(1)\n',
            '#!/usr/bin/python3\n'
            'import signal, time\n'
            'signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
            'time.sleep(60)\n')
        t0 = time.monotonic()
        res = subprocess.run([sys.executable, "-I", str(wrapper), str(game)],
                             capture_output=True, text=True, timeout=10)
        elapsed = time.monotonic() - t0
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("the render server stopped", res.stderr)
        self.assertLess(elapsed, 6.0, "wrapper hung instead of escalating to SIGKILL")

        # Case 2: game exits 0 upon SIGTERM, and trace kill/killpg against reaped PIDs.
        work2, wrapper2, game2 = self._venus_wrapper_harness(
            "server-dies-exit-zero",
            '#!/usr/bin/python3\n'
            'import socket, sys, time\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(sys.argv[sys.argv.index("--socket-path") + 1])\n'
            'sock.listen(8)\n'
            'time.sleep(0.2)\n'
            'sys.exit(1)\n',
            '#!/usr/bin/python3\n'
            'import signal, sys, time\n'
            'signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n'
            'time.sleep(60)\n')
        trace = work2 / "trace.py"
        trace.write_text(
            'import json, os, runpy, sys\n'
            'reaped = set()\n'
            'bad = []\n'
            'real_waitpid, real_kill, real_killpg = os.waitpid, os.kill, os.killpg\n'
            'def wrapped_waitpid(pid, opt):\n'
            '    done, st = real_waitpid(pid, opt)\n'
            '    if done > 0:\n'
            '        reaped.add(done)\n'
            '    return done, st\n'
            'def wrapped_kill(pid, sig):\n'
            '    if pid in reaped:\n'
            '        bad.append(["kill", pid, int(sig)])\n'
            '    return real_kill(pid, sig)\n'
            'def wrapped_killpg(pgid, sig):\n'
            '    if pgid in reaped:\n'
            '        bad.append(["killpg", pgid, int(sig)])\n'
            '    return real_killpg(pgid, sig)\n'
            'os.waitpid, os.kill, os.killpg = wrapped_waitpid, wrapped_kill, wrapped_killpg\n'
            'sys.argv = sys.argv[1:]\n'
            'try:\n'
            '    runpy.run_path(sys.argv[0], run_name="__main__")\n'
            'except SystemExit as e:\n'
            '    open(sys.argv[0] + ".bad", "w").write(json.dumps(bad))\n'
            '    raise\n')
        res2 = subprocess.run([sys.executable, "-I", str(trace), str(wrapper2), str(game2)],
                              capture_output=True, text=True, timeout=10)
        self.assertNotEqual(res2.returncode, 0, "server death must not exit 0")
        self.assertEqual(json.loads((work2 / "server.py.bad").read_text()), [],
                         "signaled an already-reaped PID")

    def test_virtualized_gpu_net_startup_kills_blocked_child_if_wrapper_exits(self):
        # If server.py exits while NET_HELPER is setting up --net (after
        # child-pid was written and a child is blocked on fd 11), sandbox-game
        # must kill $CHILD rather than write 'x' to fd 13 and orphan the game.
        bindir = self.venus_stub()
        if self.sandbox_game == repo_path("sandbox-game"):
            scripts = self.base / "venus-net-scripts"
            scripts.mkdir(exist_ok=True)
            for name in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp",
                         "sandbox-landlock", "sandbox-attach", "sandbox-uid"):
                shutil.copy2(repo_path(name), scripts / name)
            (scripts / "virtual-gpu").mkdir(exist_ok=True)
            shutil.copy2(ROOT / "virtual-gpu/xwayland-no-glamor",
                         scripts / "virtual-gpu/xwayland-no-glamor")
            self.sandbox_game = scripts / "sandbox-game"
        # Patch NET_HELPER in the temp sandbox-game copy to sleep briefly
        # (long enough for the render server to die) and return 0.
        sg_text = self.sandbox_game.read_text()
        marker = "read -r -d '' NET_HELPER <<'EOF' || true\n"
        start = sg_text.index(marker) + len(marker)
        end = sg_text.index("\nEOF\n", start)
        self.sandbox_game.write_text(
            sg_text[:start] + "import time; time.sleep(0.5)\n" + sg_text[end:])
        # Stub pasta and ip so --net passes its prerequisite checks.
        for tool in ("pasta", "ip"):
            p = bindir / tool
            p.write_text("#!/bin/sh\nexit 0\n")
            p.chmod(0o755)
        # Render server exits shortly after binding its socket (during NET_HELPER).
        server = bindir / "virgl_test_server"
        server.write_text(
            '#!/usr/bin/python3\n'
            'import socket, sys, time\n'
            'sock = socket.socket(socket.AF_UNIX)\n'
            'sock.bind(sys.argv[sys.argv.index("--socket-path") + 1])\n'
            'sock.listen(8)\n'
            'time.sleep(0.15)\n'
            'sys.exit(1)\n')
        server.chmod(0o755)
        # Fake bwrap: records server bwrap, and for game bwrap forks a child
        # that stays blocked on fd 11 (recording if it ever got unblocked!) and
        # writes that child's PID to fd 10.
        child_pid_file = self.base / "net-child.pid"
        unblocked_file = self.base / "net-child.unblocked"
        bwrap = bindir / "bwrap"
        bwrap.write_text(
            '#!/usr/bin/python3\n'
            'import json, os, sys, time\n'
            'if sys.argv[1:] == ["--help"]:\n'
            '    print("--overlay"); sys.exit(0)\n'
            'if "--socket-path" in sys.argv:\n'
            '    opts = sys.argv[1:sys.argv.index("--")]\n'
            '    binds = {}\n'
            '    i = 0\n'
            '    while i < len(opts):\n'
            '        if opts[i] in ("--bind", "--ro-bind", "--dev-bind",\n'
            '                       "--bind-try", "--ro-bind-try", "--dev-bind-try") and i + 2 < len(opts):\n'
            '            binds[opts[i + 2]] = opts[i + 1]; i += 3\n'
            '        else: i += 1\n'
            '    def remap(a):\n'
            '        if a in binds: return binds[a]\n'
            '        for d, s in binds.items():\n'
            '            if a.startswith(d + "/"): return s + a[len(d):]\n'
            '        return a\n'
            '    cmd = [remap(a) for a in sys.argv[sys.argv.index("--") + 1:]]\n'
            '    os.execv(cmd[0], cmd)\n'
            'pid = os.fork()\n'
            'if pid == 0:\n'
            '    os.close(10)\n'
            '    data = os.read(11, 1)\n'
            '    if data:\n'
            f'        open({str(unblocked_file)!r}, "w").write("ORPHANED")\n'
            '    time.sleep(30)\n'
            '    os._exit(0)\n'
            f'open({str(child_pid_file)!r}, "w").write(str(pid))\n'
            'os.write(10, json.dumps({"child-pid": pid}).encode() + b"\\n")\n'
            'os.close(10)\n'
            'os.close(11)\n'
            'time.sleep(30)\n')
        bwrap.chmod(0o755)
        res = self.cli("--virtual-gpu", "--net", "--headless", self.game, "/bin/true", check=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse(unblocked_file.exists(),
                         "blocked --net child was unblocked after server.py exited")
        if child_pid_file.exists():
            cpid = int(child_pid_file.read_text())
            def still_live(p):
                try:
                    st = Path(f"/proc/{p}/status").read_text()
                except OSError:
                    return False
                return "State:\tZ" not in st
            deadline = time.monotonic() + 3
            while still_live(cpid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(still_live(cpid),
                             "blocked --net child was left alive orphaned")

    def venus_wrapper(self, directory):
        # The server.py the launch writes, lifted from the heredoc: the fd
        # inheritance it gets is the launcher's, which no container can fake
        # through a real bwrap here.
        source = (repo_path("sandbox-game")).read_text()
        marker = 'cat > "$VENUS_DIR/server.py" 18>&- <<\'PY\'\n'
        start = source.index(marker) + len(marker)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "server.py"
        path.write_text(source[start:source.index("\nPY\n", start)] + "\n")
        return path

    def close_quietly(self, fd):
        try:
            os.close(fd)
        except OSError:
            pass

    def end_quietly(self, proc):
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()

    def venus_servers(self):
        # Any process still holding the render server's command line: the
        # stub's, or one a launch failed to clean up.
        marker = str(self.base)
        found = []
        for p in Path("/proc").glob("[0-9]*"):
            try:
                cmdline = (p / "cmdline").read_bytes().decode(errors="replace")
            except OSError:
                continue
            if "--socket-path" in cmdline and marker in cmdline:
                found.append(p)
        return found

    def test_host_display_requires_explicit_option(self):
        args = self.recorded_args("--host-x11")
        self.assertNotIn("gamescope", args)
        self.assertIn("DISPLAY", args)
        self.assertNotIn("WAYLAND_DISPLAY", args)

    def test_host_x11_authority_is_a_copy(self):
        # Bound, your 0600 file is unreadable to a uid of the sandbox's own,
        # and the systemd backend would have to share your home for it.
        auth = self.home / ".Xauthority"
        auth.write_bytes(b"cookie")
        auth.chmod(0o600)
        self.env.pop("XAUTHORITY", None)
        args = self.recorded_args("--host-x11")
        self.assertNotIn(str(auth), args)
        i = args.index("/tmp/.Xauthority")
        self.assertEqual(args[i - 2], "--ro-bind-data")

    def test_host_x11_authority_copy_goes_when_interrupted(self):
        auth = self.home / ".Xauthority"
        auth.write_bytes(b"\x01\x00cookie")
        self.env["XAUTHORITY"] = str(auth)
        self.recorded_args("--host-x11")                      # the stand-in bwrap
        python = self.base / "bin/python3"
        reached = self.base / "reached"
        python.write_text(f"""#!/bin/sh
case "$*" in *.sandbox-xauth.*) : > {reached}; kill -TERM "$PPID" ;; esac
exec {sys.executable} "$@"
""")
        python.chmod(0o755)
        result = self.cli("--host-x11", self.game, "/bin/true", check=False)
        self.assertTrue(reached.exists(), result.stderr)
        self.assertEqual(result.returncode, -signal.SIGTERM, result.stderr)
        self.assertEqual(list(self.runtime.glob(".sandbox-xauth.*")), [])

    def test_host_x11_authority_rewrites_family_local_to_wild(self):
        # FamilyLocal entries for the current host carry its real hostname, which
        # would not match --hostname localhost inside the sandbox. Only entries
        # matching this host are converted to FamilyWild; other hosts' FamilyLocal
        # entries are dropped so libXau cannot select an unrelated cookie.
        import socket, struct

        def rec(family, addr, num, name, data):
            parts = [struct.pack(">H", family)]
            for part in (addr, num, name, data):
                parts.append(struct.pack(">H", len(part)) + part)
            return b"".join(parts)

        host = socket.gethostname().encode()
        auth = self.home / ".Xauthority"
        stale = b"\x22" * 16
        cookie = b"\x11" * 16
        tcp_cookie = b"\x33" * 16
        entries = [
            rec(256, b"other-host.example", b"0", b"MIT-MAGIC-COOKIE-1", stale),
        ]
        if host != b"localhost":
            entries.append(rec(256, b"localhost", b"0", b"MIT-MAGIC-COOKIE-1", stale))
        entries.extend([
            rec(256, host, b"0", b"MIT-MAGIC-COOKIE-1", cookie),
            rec(0, b"\x7f\x00\x00\x01", b"0", b"MIT-MAGIC-COOKIE-1", tcp_cookie),
        ])
        auth.write_bytes(b"".join(entries))
        auth.chmod(0o600)
        self.env.pop("XAUTHORITY", None)
        # Capture FD 14 as bwrap would receive it.
        bindir = self.base / "bin"
        bindir.mkdir(exist_ok=True)
        out = self.base / "fd14.bin"
        recorder = bindir / "bwrap"
        recorder.write_text(
            "#!/usr/bin/env python3\n"
            "import os, pathlib, sys\n"
            "if '--help' in sys.argv:\n"
            "    print('--overlay --disable-userns --ro-bind-data')\n"
            "else:\n"
            f"    pathlib.Path({str(out)!r}).write_bytes(os.read(14, 4096))\n"
        )
        recorder.chmod(0o755)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        self.env["DISPLAY"] = ":0"
        self.cli("--host-x11", self.game, "/bin/true")
        self.assertEqual(
            out.read_bytes(),
            rec(65535, b"", b"0", b"MIT-MAGIC-COOKIE-1", cookie)
            + rec(0, b"\x7f\x00\x00\x01", b"0", b"MIT-MAGIC-COOKIE-1", tcp_cookie),
        )

    def test_host_x11_game_reads_the_authority(self):
        if not Path("/tmp/.X11-unix").is_dir():
            self.skipTest("no /tmp/.X11-unix to bind")
        auth = self.home / ".Xauthority"
        auth.write_bytes(b"\x01\x00cookie")
        auth.chmod(0o600)
        self.env.pop("XAUTHORITY", None)
        self.env["DISPLAY"] = ":123"
        result = self.cli("--host-x11", self.game, "/bin/sh", "-ec",
                          'test "$XAUTHORITY" = /tmp/.Xauthority; test ! -e /proc/self/fd/14; '
                          'od -An -c "$XAUTHORITY"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["001", "\\0", "c", "o", "o", "k", "i", "e"])

    def test_display_relay_runs_only_inside_direct_native_games(self):
        helper = "/run/sandbox-display"
        args = self.recorded_args("--name", "Some-Game", "--wayland")
        self.assertEqual(args[-6:], [
            "/usr/bin/python3", "-I", helper, "wayland", "sandbox-game-Some-Game", "/bin/true"
        ])
        self.assertLess(args.index("--attach"), len(args) - 6)
        self.assertEqual(args[args.index(helper) - 2], "--ro-bind")

        x11_args = self.recorded_args("--name", "Some-Game", "--host-x11")
        self.assertEqual(x11_args[-8:], [
            "/usr/bin/python3", "-I", helper, "x11",
            "/run/sandbox-host-x11/X123", "/tmp/.X11-unix/X123",
            "sandbox-game-Some-Game", "/bin/true",
        ])
        self.assertLess(x11_args.index("--attach"), len(x11_args) - 8)
        self.assertEqual(x11_args[x11_args.index("/run/sandbox-host-x11") - 2], "--ro-bind")
        self.assertEqual(x11_args[x11_args.index("/tmp/.X11-unix") - 1], "--dir")

        # Local DISPLAY with screen suffix (.0) and unix: prefix both map to X<n>.
        for display, sock in ((":7.0", "X7"), ("unix:4.1", "X4")):
            with self.subTest(display=display):
                self.env["DISPLAY"] = display
                local_args = json.loads(
                    self.cli("--name", "Some-Game", "--host-x11", self.game, "/bin/true").stdout
                )
                self.assertEqual(local_args[-8:], [
                    "/usr/bin/python3", "-I", helper, "x11",
                    f"/run/sandbox-host-x11/{sock}", f"/tmp/.X11-unix/{sock}",
                    "sandbox-game-Some-Game", "/bin/true",
                ])

        for options in (("--headless",), ("--wayland", "--gamescope"),
                        ("--wayland", "--env=SANDBOX_DISPLAY_RELAY=0"),
                        ("--wayland", "--env=SANDBOX_DISPLAY_RELAY=keep-class"),
                        ("--wayland", "--env=WAYLAND_DISPLAY=custom"),
                        ("--wayland", "--env=SDL_APP_ID=custom"),
                        ("--wayland", "--env=SDL_VIDEO_WAYLAND_WMCLASS=custom"),
                        ("--host-x11", "--env=SANDBOX_DISPLAY_RELAY=0"),
                        ("--host-x11", "--env=DISPLAY=:9")):
            with self.subTest(options=options):
                self.assertNotIn(helper, self.recorded_args(*options))

        # Manual class / SDL ID overrides on --host-x11 keep WM_CLIENT_MACHINE
        # stripping active with an empty APP_ID (no WM_CLASS rewriting).
        self.env["DISPLAY"] = ":123"
        for options in (("--host-x11", "--env=SANDBOX_DISPLAY_RELAY=keep-class"),
                        ("--host-x11", "--env=SDL_APP_ID=custom"),
                        ("--host-x11", "--env=SDL_VIDEO_X11_WMCLASS=custom")):
            with self.subTest(keep_class=options):
                keep_args = self.recorded_args("--name", "Some-Game", *options)
                self.assertEqual(keep_args[-8:], [
                    "/usr/bin/python3", "-I", helper, "x11",
                    "/run/sandbox-host-x11/X123", "/tmp/.X11-unix/X123",
                    "", "/bin/true",
                ])

        # Non-local TCP DISPLAY skips the socket relay and keeps host /tmp/.X11-unix read-only.
        self.env["DISPLAY"] = "localhost:10.0"
        tcp_args = json.loads(self.cli("--host-x11", self.game, "/bin/true").stdout)
        self.assertNotIn(helper, tcp_args)
        self.assertEqual(tcp_args[tcp_args.index("/tmp/.X11-unix") - 1], "--ro-bind")

        # Dedicated SDL runners skip the relay on --wayland (SDL hints suffice),
        # but keep it on --host-x11 so WM_CLIENT_MACHINE=localhost is stripped.
        self.env["DISPLAY"] = ":123"
        bundle = self.home / ".local" / "opt" / "pgmmv-player-decrypt-1"
        (bundle / "bin").mkdir(parents=True)
        player = bundle / "bin" / "pgmmv-player"
        player.write_text("#!/bin/sh\n")
        player.chmod(0o755)
        self.assertNotIn(helper, self.recorded_args("--pgmmv", "--wayland"))
        pg_x11 = self.recorded_args("--pgmmv", "--host-x11")
        self.assertIn(helper, pg_x11)

    def test_wayland_relay_can_use_the_security_context_socket(self):
        contexts = []
        self.fake_compositor([(1920, 1080, 0, 0, 0, 1920, 1080)], contexts)
        args = self.recorded_args("--wayland", "--env=SANDBOX_DISPLAY_RELAY=1")
        context = contexts.pop()
        for fd in ("listen", "close"):
            self.addCleanup(os.close, context[fd])
        self.assertEqual(args[-4:-1], ["/run/sandbox-display", "wayland", context["app_id"]])
        self.assertTrue(any("sandbox-game-wayland." in a for a in args))

    def test_native_wayland_does_not_expose_host_x(self):
        args = self.recorded_args("--wayland")
        self.assertNotIn("gamescope", args)
        self.assertNotIn("DISPLAY", args)
        self.assertIn("SDL_VIDEODRIVER", args)

    def test_direct_sdl_windows_match_the_taskbar_entry(self):
        for display, driver in (("--wayland", "WAYLAND"), ("--host-x11", "X11")):
            with self.subTest(display=display):
                hint = f"SDL_VIDEO_{driver}_WMCLASS"
                args = self.recorded_args(display, "--name", "Some-Game",
                                          "--env", "SDL_APP_ID=custom", "--env", hint + "=custom")
                for key in ("SDL_APP_ID", hint):
                    self.assertEqual(self.env_values(args, key), ["sandbox-game-Some-Game", "custom"])
                # A class set by hand is the game's own: no hint replaces it.
                args = self.recorded_args(display, "--env", "SANDBOX_DISPLAY_RELAY=keep-class")
                for key in ("SDL_APP_ID", hint):
                    self.assertEqual(self.env_values(args, key), [])

    def test_nested_and_headless_games_keep_their_own_sdl_identity(self):
        for options in ((), ("--gamescope", "--wayland"), ("--headless",)):
            with self.subTest(options=options):
                args = self.recorded_args(*options)
                for key in ("SDL_APP_ID", "SDL_VIDEO_WAYLAND_WMCLASS", "SDL_VIDEO_X11_WMCLASS"):
                    self.assertNotIn(key, args)

    def test_renpy_without_wayland_driver_gets_xwayland(self):
        # Ren'Py builds its SDL into lib/*linux-ARCH/; one without the Wayland
        # driver cannot run under --wayland, so it gets the private Xwayland.
        (self.game / "renpy").mkdir()
        lib = self.game / "lib" / f"py3-linux-{os.uname().machine}"
        lib.mkdir(parents=True)
        engine = lib / "librenpython.so"
        engine.write_bytes(b"\0SDL X11 video driver\0")
        args = self.recorded_args("--wayland")
        self.assertIn("gamescope", args)
        self.assertNotIn("SDL_VIDEODRIVER", args)
        self.assertNotIn("DISPLAY", args)
        # A build with the driver keeps native Wayland.
        engine.write_bytes(b"\0SDL X11 video driver\0SDL Wayland video driver\0")
        args = self.recorded_args("--wayland")
        self.assertNotIn("gamescope", args)
        self.assertIn("SDL_VIDEODRIVER", args)
        # The arch folder may be a symlink; it is searched all the same.
        engine.write_bytes(b"\0SDL X11 video driver\0")
        real = self.game / "lib" / "real"
        lib.rename(real)
        lib.symlink_to("real")
        self.assertIn("gamescope", self.recorded_args("--wayland"))

    # ---- descriptors, signals and closed folders ----------------------------
    def test_launch_descriptors_are_not_leaked(self):
        scripts = self.base / "fd-scripts"
        scripts.mkdir()
        for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock"):
            shutil.copy2(repo_path(name), scripts / name)
        absent = self.base / "no-hostname"
        script = scripts / "sandbox-game"
        script.write_text((repo_path("sandbox-game")).read_text().replace(
            "[ -e /etc/hostname ]", f'[ -e "{absent}" ]', 1))
        script.chmod(0o755)
        bindir = self.base / "fd-bin"
        bindir.mkdir()
        log = self.base / "bwrap-fds"
        recorder = bindir / "bwrap"
        recorder.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --help ]; then printf "%s\\n" --overlay; exit 0; fi\n'
            "for f in /proc/self/fd/*; do\n"
            f'  printf "%s %s\\n" "${{f##*/}}" "$(readlink "$f" 2>/dev/null)" >> {str(log)!r}\n'
            "done\n"
            "exit 0\n")
        recorder.chmod(0o755)
        result = subprocess.run(
            [str(script), "--headless", "--hosts", "--add-host", "10.0.0.1 fd.example",
             str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        fds = {}
        for line in log.read_text().splitlines():
            number, target = line.split(" ", 1)
            fds[int(number)] = target
        # No /etc/hostname to bind: 7 must never have been opened.
        self.assertNotIn(7, fds)
        # The lock is closed on bwrap; hosts and the boot id are there.
        self.assertNotIn(18, fds)
        self.assertIn(8, fds)
        self.assertIn(5, fds)
        # The hosts file comes from a real file, not a process substitution.
        self.assertFalse(fds[5].startswith("pipe:"), fds[5])

    def test_background_helpers_and_scopes_do_not_inherit_launcher_fds(self):
        source = (repo_path("sandbox-game")).read_text()
        self.assertNotIn("exec 8< <(", source)
        self.assertNotIn("exec 5< <(", source)
        coproc = source.split("coproc WL_CONTEXT {", 1)[1].split("\n    }", 1)[0]
        self.assertIn("4<&- 5<&- 18>&-", coproc)
        fuse = source.split("fuse-overlayfs -o", 1)[1].split("\n}", 1)[0]
        self.assertIn("4<&- 5<&- 18>&-", fuse)
        probe = source.split("probe_limits() {", 1)[1].split("\n}", 1)[0]
        self.assertIn("systemd-run --help 2>/dev/null 4<&-", probe)
        self.assertIn("14<&- 18>&- 19<&- 20<&- 21<&-)", probe)
        self.assertIn("4<&- 5<&- 6<&- 7<&- 8<&- 9<&- 14<&- 18>&- 19<&- 20<&- 21<&-", probe)
        discord = source.split('python3 -I "$DISCORD_HELPER"', 1)[1].split("\n    DISCORD_PID=$!", 1)[0]
        self.assertIn("4<&- 5<&- 6<&- 7<&- 8<&- 9<&- 14<&- 18>&- 19<&- 20<&- 21<&-", discord)

    def test_invalid_separate_uid_is_refused(self):
        capture = self.home / "game-sandboxes" / "bad-uid"
        (capture / "home").mkdir(parents=True)
        (capture / "uid").write_text("7\n")
        (capture / "home" / "save").write_text("keep\n")
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", "--name", "bad-uid",
             str(self.game), "/bin/true"],
            env={**self.env, "SANDBOX_SEPARATE_UID": "yes"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid SANDBOX_SEPARATE_UID='yes'", result.stderr)
        self.assertIn("use 0, 1 or systemd", result.stderr)
        self.assertTrue((capture / "uid").exists())
        self.assertEqual((capture / "home" / "save").read_text(), "keep\n")

    def test_new_native_game_without_exec_bit_keeps_a_fresh_machine_id(self):
        if not Path("/etc/machine-id").exists():
            self.skipTest("no host /etc/machine-id")
        binary = self.game / "Game"
        shutil.copyfile("/bin/true", binary)
        binary.chmod(0o644)
        bindir = self.base / "native-bin"
        bindir.mkdir()
        (bindir / "bwrap").write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --help ]; then printf "%s\\n" --overlay; exit 0; fi\n'
            "exit 0\n")
        (bindir / "bwrap").chmod(0o755)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", str(self.game), "/game/Game"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        capture = self.home / "game-sandboxes" / "game"
        self.assertTrue((capture / "overlay/rw/Game").exists(),
                        "the non-executable program was not copied in")
        self.assertNotEqual((capture / "machine-id").read_text().strip(),
                            Path("/etc/machine-id").read_text().strip())

    def test_signals_clean_up_and_then_reexecute_the_signal(self):
        import signal
        source = (repo_path("sandbox-game")).read_text()
        for name in ("INT", "TERM", "HUP"):
            self.assertIn(f"trap 'on_signal {name} ", source)
        for name, number in (("INT", 130), ("TERM", 143), ("HUP", 129)):
            with self.subTest(signal=name):
                marker = self.base / f"cleaned-{name}"
                script = self.base / f"signal-{name}.sh"
                script.write_text(
                    "set -u\n"
                    f"source <(sed -n '/^on_signal() {{/,/^}}/p' {repo_path('sandbox-game')})\n"
                    f"cleanup() {{ printf cleaned > {str(marker)!r}; }}\n"
                    f"trap 'on_signal {name} {number}' {name}\n"
                    f"kill -{name} $$\n"
                    "sleep 5\n")
                sig = getattr(signal, "SIG" + name)
                result = subprocess.run(
                    ["bash", str(script)], capture_output=True, text=True, timeout=15,
                    preexec_fn=lambda s=sig: signal.signal(s, signal.SIG_DFL))
                self.assertEqual(result.returncode, -sig, result.stderr)
                self.assertEqual(marker.read_text(), "cleaned")

    def net_launcher(self, net_helper):
        """A sandbox-game whose network helper is this code, for the NET path."""
        scripts = Path(tempfile.mkdtemp(dir=self.base))
        for name in ("sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock"):
            shutil.copy2(repo_path(name), scripts / name)
        source = (repo_path("sandbox-game")).read_text()
        head, rest = source.split("read -r -d '' NET_HELPER <<'EOF' || true\n", 1)
        _, tail = rest.split("\nEOF\n", 1)
        script = scripts / "sandbox-game"
        script.write_text(head + "read -r -d '' NET_HELPER <<'EOF' || true\n"
                          + net_helper + "\nEOF\n" + tail)
        script.chmod(0o755)
        return script

    def test_failed_network_start_does_not_sigpipe_the_launcher(self):
        import signal
        child = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        script = self.net_launcher("import sys\nsys.exit(0)\n")
        bindir = self.base / "net-bin"
        bindir.mkdir()
        for name in ("pasta", "bwrap"):
            (bindir / name).write_text("#!/bin/sh\nexit 0\n")
        # bwrap reports a child then goes away without ever reading its go pipe.
        (bindir / "bwrap").write_text(
            "#!/bin/bash\n"
            'if [ "$1" = --help ]; then printf "%s\\n" --overlay; exit 0; fi\n'
            f"printf '{{\"child-pid\": {child.pid}}}\\n' >&10\n"
            "exec 11<&-\n"
            "sleep 1\n"
            "exit 0\n")
        for name in ("pasta", "bwrap"):
            (bindir / name).chmod(0o755)
        result = subprocess.run(
            [str(script), "--headless", "--net", str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertNotEqual(result.returncode, -signal.SIGPIPE, result.stderr)
        self.assertIn("could not set up the sandbox's network", result.stderr)
        self.assertIsNotNone(child.poll(), "the failed start left its child running")
        self.assertTrue((self.home / "game-sandboxes/game/playtime").is_file(),
                        "the launcher died before cleanup")

    def test_cleanup_does_not_kill_a_reused_pasta_pid(self):
        pasta = self.base / "pasta-copy"
        shutil.copyfile("/bin/sleep", pasta)
        pasta.chmod(0o755)
        capture = self.home / "game-sandboxes" / "pasta-pid"
        capture.mkdir(parents=True)
        pidfile = self.base / "pasta.pid"
        script = self.base / "cleanup-pasta.sh"
        script.write_text(
            "set -u\n"
            f"source <(sed -n -e '/^cleanup() {{/,/^}}/p' -e '/^VENUS_BASE=\"\"/,/^HOST_X11_ACL=\"\"/p' "
            f"{repo_path('sandbox-game')})\n"
            f"CAP={str(capture)!r}; SEPARATE_UID=0; UIDHELPER=''; CLEANED=0\n"
            "CLEANUP=(); PROTON_LAYER=''\n"
            f"PASTA_BIN={str(pasta)!r}; PASTA_PID={str(pidfile)!r}\n"
            "unwork() { :; }; rm_proton_layer() { :; }\n"
            "remove_runtime_sockets() { :; }; end_security_context() { :; }\n"
            "end_discord_helper() { :; }; remove_discord_sockets() { :; }; release_output() { :; }\n"
            "cleanup\n")
        # Its PID now belongs to something else: leave it alone.
        victim = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(victim.wait)
        self.addCleanup(victim.kill)
        pidfile.write_text(f"{victim.pid}\n")
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(victim.poll(), "cleanup killed a PID that no longer ran pasta")
        # Still one of our pasta copies: end it.
        owned = subprocess.Popen([str(pasta), "30"])
        self.addCleanup(owned.wait)
        self.addCleanup(owned.kill)
        pidfile.write_text(f"{owned.pid}\n")
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        owned.wait(timeout=5)

    def test_closed_game_folders_do_not_block_reset_or_delete(self):
        capture = self.home / "game-sandboxes" / "closed"
        # What the game left behind: a 000 folder in its install overlay,
        # another in its home, and a save at the bottom of the first.
        closed = capture / "overlay/rw/closed"
        (closed / "save").mkdir(parents=True)
        (closed / "save/1").write_text("saved\n")
        (closed / "data").write_text("changed\n")
        locked = capture / "home/locked"
        locked.mkdir(parents=True)
        (locked / "x").write_text("home\n")
        secret = self.base / "outside-secret"
        secret.write_text("not mine\n")
        secret.chmod(0)
        self.addCleanup(lambda: secret.exists() and secret.chmod(0o600))
        (capture / "overlay/rw/link").symlink_to(secret)
        closed.chmod(0)
        locked.chmod(0)
        result = self.cli("--reset-install", "closed")
        self.assertEqual(result.returncode, 0, result.stderr)
        kept = capture / "overlay/rw" / "closed" / "save" / "1"
        self.assertEqual(kept.read_text(), "saved\n")
        self.assertEqual(kept.stat().st_mode & 0o111, 0,
                         "unlocking added an execute bit to a save file")
        self.assertFalse((capture / "overlay/rw" / "closed" / "data").exists())
        self.assertEqual(secret.stat().st_mode & 0o777, 0,
                         "unlocking followed a link out of the capture")
        # The same, for --delete, with a fresh closed folder in the home.
        still = capture / "home/still-closed"
        (still / "inside").mkdir(parents=True)
        (still / "inside/file").write_text("x")
        still.chmod(0)
        result = self.cli("--delete", "closed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(capture.exists())

    def test_exec_bit_reclaims_before_reading_a_closed_copy(self):
        (self.game / "bin").mkdir()
        shutil.copyfile("/bin/true", self.game / "bin/Game")
        (self.game / "bin/Game").chmod(0o644)
        capture = self.home / "game-sandboxes" / "game"
        copy = capture / "overlay/rw/bin/Game"
        copy.parent.mkdir(parents=True)
        shutil.copyfile("/bin/true", copy)
        copy.chmod(0)
        script = self.base / "exec-bit-closed.sh"
        script.write_text(
            "set -euo pipefail\n"
            f"source <(sed -n '/^exec_bit() {{/,/^}}/p' {repo_path('sandbox-game')})\n"
            f"GAMEDIR={str(self.game)!r}; CAP={str(capture)!r}\n"
            "SEPARATE_UID=1; RECLAIMED=0; EXEC_PREFIX=()\n"
            "elf_programs() { printf 'elf\\n'; }\n"
            f"mine() {{ chmod 0644 {str(copy)!r}; RECLAIMED=1; }}\n"
            "exec_bit /game/bin/Game\n")
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(copy.stat().st_mode & 0o100)
        # Even if the file stays 000 after reclaim, exec_bit must not abort the launch.
        copy.chmod(0)
        script.write_text(
            "set -euo pipefail\n"
            f"source <(sed -n '/^exec_bit() {{/,/^}}/p' {repo_path('sandbox-game')})\n"
            f"GAMEDIR={str(self.game)!r}; CAP={str(capture)!r}\n"
            "SEPARATE_UID=1; RECLAIMED=0; EXEC_PREFIX=()\n"
            "elf_programs() { printf 'elf\\n'; }\n"
            "mine() { RECLAIMED=1; }\n"
            "exec_bit /game/bin/Game\n")
        result = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_writable_hosts_reclaims_before_reading(self):
        source = (repo_path("sandbox-game")).read_text()
        block = source.split('if [ "$HOSTS_RW" = 1 ]; then', 1)[1]
        block = block.split("        exec 4<<", 1)[0]
        self.assertIn("mine ||", block)
        self.assertIn('chmod u+r -- "$CAP/hosts"', block)
        self.assertLess(block.index("mine ||"), block.index('hosts_inherited "$CAP/hosts"'))
        # A 000 hosts file left by the game must not fail --hosts-writable on relaunch.
        capture = self.home / "game-sandboxes" / "hosts-closed"
        capture.mkdir(parents=True)
        hosts = capture / "hosts"
        hosts.write_text("127.0.0.1 localhost\n")
        hosts.chmod(0)
        bindir = self.base / "hosts-bin"
        bindir.mkdir()
        (bindir / "bwrap").write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --help ]; then printf "%s\\n" --overlay; exit 0; fi\n'
            "exit 0\n")
        (bindir / "bwrap").chmod(0o755)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", "--name", "hosts-closed",
             "--hosts-writable", "--add-host", "10.0.0.9 game.example",
             str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("10.0.0.9 game.example", hosts.read_text())


    def test_launcher_does_not_notify_game_printed_warnings(self):
        game = self.base / "notify-game"
        game.mkdir()
        (game / "start.sh").write_text("#!/bin/sh\nexit 0\n")
        (game / "start.sh").chmod(0o755)
        bindir = self.base / "notify-bin"
        bindir.mkdir()
        wrapper = bindir / "sandbox-game"
        wrapper.write_text(
            "#!/bin/bash\n"
            f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
            "printf 'sandbox-game: warning: LEGIT\\n' >&2\n"
            '[ -z "${SANDBOX_WARNING_BOUNDARY:-}" ] || '
            'stat -L -c %s /proc/self/fd/2 > "$SANDBOX_WARNING_BOUNDARY"\n'
            "printf 'sandbox-game: warning: SPOOFED\\n' >&2\n"
            "sleep 4\n")
        wrapper.chmod(0o755)
        notify = bindir / "notify-send"
        notify_log = self.base / "notifications"
        notify.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{notify_log}"\n')
        notify.chmod(0o755)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        env = {**self.env, "SANDBOX_BACKEND": str(wrapper),
               "PATH": str(bindir) + ":/usr/bin:/bin",
               "NAUTILUS_SCRIPT_SELECTED_FILE_PATHS": str(game)}
        result = subprocess.run([str(repo_path("Sandbox game"))], env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(notify_log.is_file(), "no notification was attempted")
        notifications = notify_log.read_text()
        self.assertIn("LEGIT", notifications)
        self.assertNotIn("SPOOFED", notifications)
        self.assertIn("SPOOFED", (self.home / "game-sandboxes" / "notify-game" /
                                  "lastrun.log").read_text())

    def test_a_second_launch_keeps_the_running_games_log(self):
        (self.game / "start.sh").write_text("#!/bin/sh\nexit 0\n")
        (self.game / "start.sh").chmod(0o755)
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        capture.mkdir(parents=True)
        log = capture / "lastrun.log"
        log.write_text("the running game's log\n")
        bindir = self.base / "busy-bin"
        bindir.mkdir()
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        'echo "\'game\' is already running" >&2\n'
                        'exit 1\n')
        stub.chmod(0o755)
        notify = bindir / "notify-send"
        notify.write_text("#!/bin/sh\nexit 0\n")
        notify.chmod(0o755)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True, exist_ok=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        env = {**self.env, "SANDBOX_BACKEND": str(stub),
               "PATH": str(bindir) + ":/usr/bin:/bin",
               "NAUTILUS_SCRIPT_SELECTED_FILE_PATHS": str(self.game),
               "SANDBOX_DIALOG": str(ROOT / "tests" / "dialog_recorder.py"),
               "DIALOG_RECORD": str(self.base / "failure.json"),
               "DIALOG_EXIT": "1"}
        result = subprocess.run([str(repo_path("Sandbox game"))], env=env,
                                capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(log.read_text(), "the running game's log\n")
        self.assertIn("already running", (self.base / "failure.json").read_text())

    def test_nautilus_selection_keeps_newlines_and_refuses_multiple_paths(self):
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        recorded = self.base / "stopped-args"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        weird = self.base / "odd\nname"
        weird.mkdir()
        self.prepare_dialog([])
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"
        self.env["DIALOG_EXIT"] = "0"
        result = subprocess.run([str(repo_path("Stop sandboxed game")), str(weird)],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(recorded.read_text().splitlines()[0], "--stop")
        recorded.unlink()
        self.env.pop("DIALOG_EXIT")
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = f"{weird}\n{self.game}\n"
        result = subprocess.run([str(repo_path("Stop sandboxed game"))],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Select one file or folder", result.stderr)
        self.assertFalse(recorded.exists())

    def test_nwjs_runtime_entry_named_like_the_game_is_not_lost(self):
        game = self.base / "games" / "lib"
        (game / "www").mkdir(parents=True)
        (game / "www" / "index.html").write_text("")
        (game / "package.json").write_text('{"name": "", "main": "www/index.html"}')
        nwjs = self.base / "nwjs"
        (nwjs / "lib").mkdir(parents=True)
        (nwjs / "lib" / "runtime").write_text("")
        (nwjs / "nw").write_text('#!/bin/sh\n[ -d "${0%/*}/lib" ] && echo runtime-linked\n'
                                 '[ "$0" -ef /nwjs/nw ] && echo same\n')
        (nwjs / "nw").chmod(0o755)
        self.env["NWJS_DIR"] = str(nwjs)
        bindir = self.home / ".local" / "bin"
        bindir.mkdir(parents=True)
        helpers = self.home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        for helper in ("sandbox-game-lib", "nwjs-casefold.js"):
            (helpers / helper).symlink_to(repo_path(helper))
        recorded = self.base / "launched"
        stub = bindir / "sandbox-game"
        stub.write_text('#!/bin/sh\n'
                        f'[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\0" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        self.env["PATH"] = "/usr/bin:/bin"
        self.env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"] = str(game)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=self.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = recorded.read_text().split("\0")[:-1]
        mounts = [args[i:i + 3] for i, word in enumerate(args) if word == "--ro"]
        self.assertIn(["--ro", str(nwjs / "nw"), "/tmp/nwrun/nw"], mounts)
        command = args[args.index(str(game)) + 1:]
        self.assertEqual(command[command.index("_") + 4], "/tmp/nwrun/nw")

    def test_nwjs_casefold_handles_paths_cache_writes_and_url_edges(self):
        runtime = self.base / "casefold-runtime"
        app = runtime / "app"
        (app / "Img" / "Pictures").mkdir(parents=True)
        (app / "Img" / "Pictures" / "b.png").write_text("image")
        (app / "Save").mkdir()
        (app / "fonts").mkdir()
        (app / "fonts" / "font)x.woff").write_text("font")
        (runtime / "Outside").mkdir()
        (runtime / "Outside" / "File.txt").write_text("outside")
        script = r'''
const assert = require("assert");
const fs = require("fs");
const path = require("path");
const root = process.argv[2];
const casefold = process.argv[3];
const runtime = path.dirname(root);
class Media {
    get src() { return this._src; }
    set src(value) { this._src = value; }
}
class FakeRequest {
    constructor(url, init) {
        this.url = typeof url === "string" ? url : url.url;
        if (init && typeof init === "object") {
            this.method = init.method || "GET";
        }
    }
}
class FakeElement {
    setAttribute(name, value) { this.attributes = this.attributes || {}; this.attributes[name] = value; }
}
class FakeAudio {
    constructor(src) { this.src = src; }
}
class FakeFontFace {
    constructor(family, source) { this.source = source; }
}
global.Request = FakeRequest;
global.Element = FakeElement;
global.Audio = FakeAudio;
global.FontFace = FakeFontFace;
global.HTMLImageElement = Media;
global.HTMLMediaElement = Media;
global.HTMLSourceElement = Media;
global.XMLHttpRequest = class { open() {} };
let fetched = null;
global.window = {
    fetch: async (input) => { fetched = input; return input; },
    FontFace: FakeFontFace, Audio: FakeAudio, Element: FakeElement,
};
global.document = { baseURI: "chrome-extension://test/" };
global.location = { protocol: "chrome-extension:", host: "test" };
global.nw = { __dirname: root };
require(casefold);

fs.writeFileSync(path.join(runtime, "cwd.txt"), "cwd");
process.chdir(runtime);
// An existing CWD-relative path outside the app stays outside it.
assert.strictEqual(fs.readFileSync("cwd.txt", "utf8"), "cwd");
// A relative path that only exists in the app is found there.
fs.writeFileSync(path.join(root, "root.txt"), "root");
assert.strictEqual(fs.readFileSync("root.txt", "utf8"), "root");
// Windows separators are separators on the Linux side too.
assert.strictEqual(fs.readFileSync(root + "\\img\\pictures\\B.PNG", "utf8"), "image");

// A recursive mkdir below a cached, missing folder is visible at once.
fs.readdirSync(root);
fs.mkdirSync(path.join(root, "New", "Deep"), { recursive: true });
assert(fs.existsSync(path.join(root, "New")));
assert(fs.existsSync(path.join(root, "new", "deep")));
fs.mkdirSync(path.join(root, "SAVE", "Sub"), { recursive: true });
assert(fs.existsSync(path.join(root, "Save", "Sub")));
assert(!fs.readdirSync(root).includes("SAVE"));

// Renaming and removing a folder drops its old listing and old children.
fs.mkdirSync(path.join(root, "Old", "Child"), { recursive: true });
fs.readdirSync(path.join(root, "Old"));
fs.renameSync(path.join(root, "Old"), path.join(root, "Moved"));
assert(!fs.existsSync(path.join(root, "Old")));
assert(fs.existsSync(path.join(root, "Moved", "Child")));
fs.rmSync(path.join(root, "Moved"), { recursive: true });
assert(!fs.existsSync(path.join(root, "Moved")));
fs.mkdirSync(path.join(root, "Moved"));
assert(fs.existsSync(path.join(root, "Moved")));

// A differently-cased existing file is changed, not duplicated.
fs.writeFileSync(path.join(root, "Save", "old.sav"), "old");
fs.writeFileSync(path.join(root, "SAVE", "OLD.SAV"), "new");
assert.strictEqual(fs.readFileSync(path.join(root, "Save", "old.sav"), "utf8"), "new");
assert.deepStrictEqual(fs.readdirSync(path.join(root, "Save"))
                       .filter((name) => /^old\.sav$/i.test(name)), ["old.sav"]);
const fd = fs.openSync(path.join(root, "SAVE", "OLD.SAV"), "w");
fs.writeSync(fd, "open");
fs.closeSync(fd);
assert.strictEqual(fs.readFileSync(path.join(root, "Save", "old.sav"), "utf8"), "open");

// URLs: repeated slashes fold, while encoded slashes and dot segments do not
// get past the app folder.
const image = new Media();
image.src = "chrome-extension://test//img//pictures/B.PNG";
assert(image.src.endsWith("/Img/Pictures/b.png"), image.src);
image.src = "//test/img/pictures/B.PNG";
assert(image.src.endsWith("/Img/Pictures/b.png"), image.src);
for (const bad of ["chrome-extension://test/../Outside/File.txt",
                   "chrome-extension://test/img%2F..%2F..%2FOutside/File.txt",
                   "chrome-extension://test/%2e%2e/Outside/File.txt"]) {
    image.src = bad;
    assert.strictEqual(image.src, bad);
}
const element = new Element();
element.setAttribute("src", "chrome-extension://test/img/pictures/B.PNG");
assert(element.attributes.src.endsWith("/Img/Pictures/b.png"), element.attributes.src);
element.setAttribute("href", "https://example.com/Outside");
assert.strictEqual(element.attributes.href, "https://example.com/Outside");
const audio = new Audio("chrome-extension://test/img/pictures/B.PNG");
assert(audio.src.endsWith("/Img/Pictures/b.png"), audio.src);
const font = new window.FontFace("x", 'url("chrome-extension://test/fonts/FONT)X.WOFF")');
assert(font.source.includes("/fonts/font)x.woff"), font.source);

async function main() {
    const request = new Request("chrome-extension://test/img/pictures/B.PNG");
    await window.fetch(request);
    assert(fetched instanceof Request);
    assert(fetched.url.endsWith("/Img/Pictures/b.png"), fetched.url);
    fs.writeFileSync(path.join(root, "Save", "stream.sav"), "stream");
    await new Promise((resolve, reject) => {
        const stream = fs.createWriteStream(path.join(root, "SAVE", "STREAM.SAV"));
        stream.on("error", reject);
        stream.on("close", resolve);
        stream.end("streamed");
    });
    assert.strictEqual(fs.readFileSync(path.join(root, "Save", "stream.sav"), "utf8"),
                       "streamed");
    assert(!fs.readdirSync(path.join(root, "Save")).includes("STREAM.SAV"));
    console.log("casefold edges ok");
}
main().catch((error) => { console.error(error); process.exit(1); });
'''
        result = subprocess.run(["node", "-e", script, "casefold", str(app),
                                 str(repo_path("nwjs-casefold.js"))],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("casefold edges ok", result.stdout)

    def test_completion_handles_globs_spaces_and_boolean_options(self):
        bindir = self.base / "completion-bin"
        bindir.mkdir()
        fake = bindir / "sandbox-game"
        fake.write_text('#!/bin/sh\n'
                        'case "$1" in\n'
                        '  --list-proton) printf "%s\\n" "Proton - Experimental" "GE-Proton9-1" ;;\n'
                        '  --list-nwjs) printf "%s\\n" "0.50.0" "0.40.0" ;;\n'
                        'esac\n')
        fake.chmod(0o755)
        gamedir = self.base / "game with space"
        (gamedir / "spaced dir").mkdir(parents=True)
        (gamedir / "spaced dir" / "deep file.txt").write_text("")
        (gamedir / "star*file").write_text("")
        (gamedir / "starXfile").write_text("")
        def complete(*words):
            script = r'''
                _init_completion() {
                    cur=${COMP_WORDS[COMP_CWORD]}
                    prev=${COMP_WORDS[COMP_CWORD-1]}
                    words=("${COMP_WORDS[@]}")
                    cword=$COMP_CWORD
                }
                _filedir() { COMPREPLY=(/host/); }
                source "$1"
                shift
                COMP_WORDS=("$@")
                COMP_CWORD=$(( ${#COMP_WORDS[@]} - 1 ))
                COMP_LINE="${COMP_WORDS[*]}"; COMP_POINT=${#COMP_LINE}
                _sandbox_game sandbox-game "${COMP_WORDS[COMP_CWORD]}" \
                    "${COMP_WORDS[COMP_CWORD-1]}" 2>/dev/null
                if (( ${#COMPREPLY[@]} )); then printf '%s\n' "${COMPREPLY[@]}"; fi
            '''
            env = {**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"}
            result = subprocess.run(
                ["bash", "-c", script, "tab", str(ROOT / "completions" / "sandbox-game"), *words],
                env=env, cwd=self.base, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.splitlines()
        self.assertEqual(complete("sandbox-game", str(gamedir), "/game/star*file"),
                         ["/game/star*file"])
        self.assertEqual(complete("sandbox-game", str(gamedir), "/game/spaced dir/de"),
                         ["/game/spaced dir/deep file.txt"])
        self.assertEqual(complete("sandbox-game", "--proton=Pro"),
                         [r"--proton=Proton\ -\ Experimental"])
        self.assertEqual(complete("sandbox-game", "--nwjs-version", ""),
                         ["0.50.0", "0.40.0"])
        self.assertEqual(complete("sandbox-game", "--nwjs-version=0"),
                         ["--nwjs-version=0.50.0", "--nwjs-version=0.40.0"])
        self.assertEqual(complete("sandbox-game", "--gamescope", "--wa"),
                         ["--wayland", "--wayland-x11"])
        self.assertEqual(complete("sandbox-game", "--print-name", "--he"),
                         ["--headless", "--help"])
        self.assertEqual(complete("sandbox-game", "--x11-exe", "/us"), [])

    def test_options_with_separate_values_report_missing_ones(self):
        cases = (
            (["--name"], "--name needs a sandbox name"),
            (["--ro"], "--ro needs SRC and DST"),
            (["--ro", "only-a-source"], "--ro needs SRC and DST"),
            (["--env"], "--env wants KEY=VALUE"),
            (["--env", ""], "--env wants KEY=VALUE"),
            (["--env", "=value"], "--env wants KEY=VALUE"),
            (["--stop"], "--stop needs a sandbox name"),
            (["--delete"], "--delete needs a sandbox name"),
            (["--reset-install"], "--reset-install needs a sandbox name"),
            (["--allow-lan"], "--allow-lan needs a list of addresses"),
            (["--add-host"], "--add-host needs"),
            (["--x11-backend"], "--x11-backend needs gamescope or satellite"),
            (["--x11-exe"], "--x11-exe needs an executable name"),
            (["--require"], "--require needs a list"),
            (["--require="], "--require needs a list"),
            (["--nwjs-version"], "--nwjs-version needs a version"),
        )
        for args, message in cases:
            with self.subTest(args=args):
                result = self.cli(*args, check=False)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn("unbound variable", result.stderr)

    def test_launcher_library_survives_unreadable_subdirectories(self):
        if os.geteuid() == 0:
            self.skipTest("root can read every directory")
        game = self.base / "unreadable" / "Game"
        (game / "data").mkdir(parents=True)
        (game / "locked").mkdir()
        (game / "data" / "Game.exe").write_text("x")
        (game / "data" / "project.json").write_text("{}")
        (game / "run.sh").write_text("#!/bin/sh\n")
        shutil.copy2("/bin/true", game / "app")
        (game / "app.runtimeconfig.json").write_text(
            '{"runtimeOptions": {"frameworks": [{"name": "Microsoft.NETCore.App"}]}}')
        (game / "locked" / "hidden.exe").write_text("x")
        (game / "locked").chmod(0)
        try:
            script = f'''set -euo pipefail
. {str(repo_path("sandbox-game-lib"))!r}
game={str(game)!r}
exes="$(find_exes "$game")"
[[ "$exes" == *data/Game.exe* ]]
scripts="$(native_scripts "$game")"
[[ "$scripts" == *run.sh* ]]
bins="$(native_binaries "$game")"
[[ "$bins" == *app* ]]
is_pgmmv "$game"
has_windows_exe "$game"
is_dotnet "$game"
printf 'ok\\n'
'''
            result = subprocess.run(["bash", "-s"], input=script, text=True, env=self.env,
                                    capture_output=True, timeout=30)
        finally:
            (game / "locked").chmod(0o700)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_rank_launchers_handles_slashes_and_backslashes_literally(self):
        script = f'. {str(repo_path("sandbox-game-lib"))!r}\nrank_launchers "$RANK_DIR" unins'
        cases = (
            ("Game///", "5\t/a/Game.exe\n10\t/a/Other.exe\n", "/a/Game.exe"),
            ("foo\\nbar", "5\t/a/foo\\nbar\n10\t/a/other\n", "/a/foo\\nbar"),
            ("/", "10\t/a/Game.exe\n5\t/a/other\n", "/a/Game.exe"),
        )
        for directory, lines, first in cases:
            with self.subTest(directory=directory):
                result = subprocess.run(["bash", "-c", script], input=lines, text=True,
                                        env={**self.env, "RANK_DIR": directory},
                                        capture_output=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines()[0], first)

    def test_parse_requirements_reads_every_line(self):
        script = f'''set -euo pipefail
. {str(repo_path("sandbox-game-lib"))!r}
R_REQUIRE=
parse_requirements "audio,
seccomp\tlimits"
printf '%s\\n' "$R_REQUIRE"
if parse_requirements "audio
bogus"; then exit 9; fi
'''
        result = subprocess.run(["bash", "-s"], input=script, text=True, env=self.env,
                                capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "limits audio seccomp")
        self.assertIn("unknown protection requirement 'bogus'", result.stderr)

    def test_uid_helper_honours_override_and_install_locations(self):
        libdir = self.base / "uidlib"
        libdir.mkdir()
        lib = libdir / "sandbox-game-lib"
        shutil.copy2(repo_path("sandbox-game-lib"), lib)
        env = {**self.env, "HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        env.pop("SANDBOX_UID_HELPER", None)

        def resolved(extra=None):
            result = subprocess.run(
                ["bash", "-c", f'. {str(lib)!r}; printf "%s\\n" "$SANDBOX_UID_HELPER"'],
                env={**env, **(extra or {})}, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        sibling = libdir / "sandbox-uid"
        self.assertEqual(resolved(), "")
        sibling.write_text("#!/bin/sh\n")
        sibling.chmod(0o755)
        self.assertEqual(resolved(), str(sibling))
        sibling.unlink()
        override = self.base / "override-uid"
        override.write_text("#!/bin/sh\n")
        override.chmod(0o755)
        self.assertEqual(resolved({"SANDBOX_UID_HELPER": str(override)}), str(override))
        installed = self.home / ".local" / "lib" / "sandbox-game" / "sandbox-uid"
        installed.parent.mkdir(parents=True)
        installed.write_text("#!/bin/sh\n")
        installed.chmod(0o755)
        self.assertEqual(resolved(), str(installed))
        installed.unlink()
        bindir = self.base / "uid-bin"
        bindir.mkdir()
        onpath = bindir / "sandbox-uid"
        onpath.write_text("#!/bin/sh\n")
        onpath.chmod(0o755)
        self.assertEqual(resolved({"PATH": str(bindir) + ":/usr/bin:/bin"}), str(onpath))

    def test_gamescope_size_options_accept_all_spellings(self):
        source = (repo_path("sandbox-game-lib")).read_text()
        start = source.index("    ga_parse() {")
        end = source.index("    ga_join() {", start)
        function = source[start:end]
        script = ("set -euo pipefail\n" + function
                  + '\nga_parse "$GA_ARGS"\n'
                    'printf "%s|%s|%s|%s\\n" "$GA_WIDTH" "$GA_HEIGHT" "$GA_FULL" "${GA_REST[*]}"\n')
        cases = (
            ("-W 1920 -H 1080", "1920|1080|0|"),
            ("--output-width 1920 --output-height 1080", "1920|1080|0|"),
            ("--output-width=1920 --output-height=1080", "1920|1080|0|"),
            ("-W1920 -H1080", "1920|1080|0|"),
            ("-Wfoo -Hbar --adaptive-sync", "||0|-Wfoo -Hbar --adaptive-sync"),
            ("--adaptive-sync -W=1920", "||0|--adaptive-sync -W=1920"),
        )
        for given, expected in cases:
            with self.subTest(given=given):
                result = subprocess.run(["bash", "-c", script], env={**self.env, "GA_ARGS": given},
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), expected)

    def test_host_oui_uses_default_when_ip_is_missing_or_fails(self):
        source = (repo_path("sandbox-game")).read_text()
        function = "host_oui() {" + source.split("host_oui() {", 1)[1].split("\n}\n", 1)[0] + "\n}"
        script = function + "\nhost_oui\n"
        bindir = self.base / "oui-bin"
        bindir.mkdir()
        ip = bindir / "ip"
        bash = shutil.which("bash") or "/bin/bash"
        cases = (
            ("missing", None, str(bindir)),
            ("fails", "#!/bin/sh\nexit 1\n", str(bindir) + ":/usr/bin:/bin"),
            ("empty", "#!/bin/sh\nexit 0\n", str(bindir) + ":/usr/bin:/bin"),
            ("no dev", "#!/bin/sh\nprintf 'default via 192.0.2.1\\n'\n",
             str(bindir) + ":/usr/bin:/bin"),
        )
        for label, body, path in cases:
            with self.subTest(case=label):
                if body is None:
                    ip.unlink(missing_ok=True)
                else:
                    ip.write_text(body)
                    ip.chmod(0o755)
                result = subprocess.run([bash, "-c", script], env={**self.env, "PATH": path},
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "00:e0:4c")

    def test_stale_pasta_avx2_copy_is_removed_when_upstream_has_none(self):
        scripts = self.base / "pasta-copy"
        scripts.mkdir()
        for name in ("sandbox-game", "sandbox-game-lib"):
            shutil.copy2(repo_path(name), scripts / name)
        marker = "    # cleanup() ends pasta with the game, by the pid it writes here; labeled\n"
        source = (scripts / "sandbox-game").read_text()
        self.assertIn(marker, source)
        (scripts / "sandbox-game").write_text(source.replace(marker, "    exit 0\n" + marker, 1))
        (scripts / "sandbox-game").chmod(0o755)
        bindir = self.base / "pasta-bin"
        bindir.mkdir()
        pasta = bindir / "pasta"
        pasta.write_text("#!/bin/sh\nexit 0\n")
        pasta.chmod(0o755)
        # Only needed where bwrap has no --overlay; it still lets the run reach
        # the pasta copy, which is what this checks.
        fuse = bindir / "fuse-overlayfs"
        fuse.write_text("#!/bin/sh\nexit 0\n")
        fuse.chmod(0o755)
        copies = self.runtime / "sandbox-game"
        copies.mkdir()
        stale = copies / "pasta-stale-pasta.avx2"
        stale.write_text("stale")
        result = subprocess.run(
            [str(scripts / "sandbox-game"), "--net", "--headless", "--name", "pasta-stale",
             str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((copies / "pasta-stale-pasta").read_text(), pasta.read_text())
        self.assertFalse(stale.exists())

    def test_net_setup_failure_ends_with_status_one(self):
        # "could not set up the sandbox's network; not starting the game" is
        # a failure whatever status bwrap itself ended with.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        bindir = self.base / "net-bin"
        bindir.mkdir()
        ip = bindir / "ip"
        ip.write_text("#!/bin/sh\nexit 1\n")
        ip.chmod(0o755)
        result = subprocess.run(
            [str(repo_path("sandbox-game")), "--headless", "--net", "--name", "net-fail",
             str(self.game), "/bin/true"],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("could not set up the sandbox's network", result.stderr)

    def test_a_signal_during_net_setup_kills_the_blocked_sandbox(self):
        # SIGINT while the network is being set up: the sandbox's pid 1 is
        # blocked on the go pipe, --die-with-parent not armed yet, so the
        # cleanup has to kill it too -- killing only the outer bwrap would
        # reparent it, and the pipe closing would start the game orphaned.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        if self.pasta_policy_loaded():
            self.skipTest("a stand-in pasta cannot run in the sandbox_pasta_t domain")
        import signal
        bindir = self.base / "sig-bin"
        bindir.mkdir()
        started = self.base / "pasta-started"
        pasta = bindir / "pasta"
        pasta.write_text(f"""#!/bin/sh
: > {started}
sleep 3
exit 0
""")
        pasta.chmod(0o755)
        marker = self.home / "game-sandboxes" / "sig-race" / "home" / "ran"
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--net", "--name", "sig-race",
             str(self.game), "/bin/sh", "-c", 'touch "$HOME/ran"'],
            env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if started.exists() or proc.poll() is not None:
                break
            time.sleep(0.1)
        self.assertTrue(started.exists(),
                        "the stub pasta never ran"
                        + ("" if proc.poll() is None else f"; sandbox-game exited {proc.returncode}"))
        proc.send_signal(signal.SIGINT)
        proc.wait(timeout=30)
        # Cleaned up, then ended by the same signal again (on_signal), or 130
        # where that re-raise could not end it.
        self.assertIn(proc.returncode, (-signal.SIGINT, 130))
        # The interrupted setup still holds the go pipe until its stub pasta
        # is done; only after that could a reparented pid 1 wake and run.
        for _ in range(100):
            if marker.exists():
                break
            time.sleep(0.1)
        self.assertFalse(marker.exists(), "the game started although the launch was interrupted")

    def test_the_sandboxed_bwrap_gets_default_int_and_quit_dispositions(self):
        # A job backgrounded in a shell without job control inherits SIGINT
        # and SIGQUIT ignored, and dispositions survive exec; the launch
        # resets both, so a Ctrl-C reaches the sandbox itself.
        name = "sig-disposition"
        proc = subprocess.Popen(
            [str(repo_path("sandbox-game")), "--headless", "--name", name,
             str(self.game), "/bin/sh", "-c", "echo ready; exec sleep 60"],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.kill)
        self.assertEqual(proc.stdout.readline().strip(), "ready",
                         proc.stderr.read() if proc.poll() is not None else "")

        def sigign():
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    argv = (p / "cmdline").read_bytes().split(b"\0")
                    status = (p / "status").read_text()
                except OSError:
                    continue
                if not argv or os.path.basename(argv[0].decode()) != "bwrap":
                    continue
                if f"game-sandboxes/{name}/home".encode() not in b"\0".join(argv):
                    continue
                mask = re.search(r"^SigIgn:\s*([0-9a-f]+)$", status, re.M)
                if mask:
                    return int(mask.group(1), 16)
            return None

        mask = sigign()
        self.assertIsNotNone(mask, "the sandbox's outer bwrap was not found")
        # SIGINT is bit 1 and SIGQUIT bit 2 of the mask.
        self.assertEqual(mask & 0x6, 0, hex(mask))

    def test_pasta_runs_without_the_launchers_terminal_and_reports_on_ours(self):
        # Under the sandbox_pasta_t policy the terminal's fds are denied and
        # replaced by /dev/null; pasta gets none to begin with, and what it
        # says on stderr still reaches the launcher's own.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        if self.pasta_policy_loaded():
            self.skipTest("a stand-in pasta cannot run in the sandbox_pasta_t domain")
        bindir = self.base / "pasta-bin"
        bindir.mkdir()
        records = self.base / "pasta-fds"
        source = self.base / "launch-input"
        source.write_text("stdin for pasta\n")
        pasta = bindir / "pasta"
        pasta.write_text(f"""#!/bin/sh
in=$(readlink /proc/$$/fd/0) out=$(readlink /proc/$$/fd/1)
printf '0=%s\\n1=%s\\n' "$in" "$out" > {records}
echo stub pasta on stderr >&2
exit 0
""")
        pasta.chmod(0o755)
        with source.open() as stream:
            result = subprocess.run(
                [str(repo_path("sandbox-game")), "--headless", "--net", "--name", "pasta-stdio",
                 str(self.game), "/bin/true"],
                env={**self.env, "PATH": str(bindir) + ":/usr/bin:/bin"},
                stdin=stream, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        fds = dict(row.split("=", 1) for row in records.read_text().splitlines())
        self.assertEqual(fds["0"], "/dev/null", "pasta was handed the launcher's stdin")
        self.assertEqual(fds["1"], "/dev/null", "pasta was handed the launcher's stdout")
        self.assertIn("stub pasta on stderr", result.stderr)

    def test_proton_waits_with_dist_wineserver_as_fallback(self):
        source = (repo_path("sandbox-game")).read_text()
        opening = "set -- /bin/sh -c '"
        start = source.index(opening) + len(opening)
        end = source.index("' sh /proton/proton run", start)
        proton = self.base / "proton-dist"
        dist = proton / "dist" / "bin"
        dist.mkdir(parents=True)
        snippet = source[start:end].replace("/proton", str(proton))
        runner = proton / "proton"
        runner.write_text("#!/bin/sh\nexit 3\n")
        runner.chmod(0o755)
        mark = self.base / "wineserver-mark"
        wineserver = dist / "wineserver"
        wineserver.write_text('#!/bin/sh\nprintf "%s\\n" "$WINEPREFIX" > "$WINESERVER_MARK"\n')
        wineserver.chmod(0o755)
        result = subprocess.run(
            ["bash", "-c", snippet, "sh", str(runner), "run"],
            env={**self.env, "WINESERVER_MARK": str(mark)},
            capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(mark.read_text().strip(), "/compat/pfx")

    def test_check_accepts_audio_requirement_under_a_uid_of_its_own(self):
        for value in ("1", "systemd"):
            self.save_prefs(f"uid-audio-{value}", f"require=audio\nseparate_uid={value}\n")
        self.save_prefs("uid-audio-0", "require=audio\nseparate_uid=0\n")
        out = self.cli("--check", check=False).stdout
        for value in ("1", "systemd"):
            self.assertRegex(out, rf"ok\s+require\s+uid-audio-{value}: audio")
        self.assertRegex(out, r"!!\s+require\s+uid-audio-0: audio; cannot launch here: audio: no playback-only")

    def test_check_fails_an_audio_requirement_on_an_invalid_uid_setting(self):
        # A launch refuses an invalid SANDBOX_SEPARATE_UID outright; --check
        # must not count "false" as a uid of its own that needs no sound
        # server, but fail the requirement as the launch would.
        self.save_prefs("uid-audio-invalid", "require=audio\n")
        self.env["SANDBOX_SEPARATE_UID"] = "false"
        out = self.cli("--check", check=False).stdout
        self.assertRegex(out, r"!!\s+require\s+uid-audio-invalid: audio; cannot launch here: "
                         r"audio: invalid SANDBOX_SEPARATE_UID='false' \(use 0, 1 or systemd\)")


def separate_uid_missing():
    """Why SANDBOX_SEPARATE_UID cannot run here, or None."""
    for tool in ("newuidmap", "newgidmap", "nsenter", "setfacl", "fuse-overlayfs"):
        if not shutil.which(tool):
            return f"{tool} is not installed"
    if Path("/proc/self/uid_map").read_text().split() != ["0", "0", "4294967295"]:
        return "already in a user namespace"
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    for path in ("/etc/subuid", "/etc/subgid"):
        try:
            lines = Path(path).read_text().splitlines()
        except OSError:
            lines = []
        if not any(l.split(":")[0] in (me, str(os.getuid())) and int(l.split(":")[2]) > 50064
                   for l in lines if l.count(":") == 2):
            return f"no subordinate range for {me} in {path}"
    return None


@takes_turns("subordinate uids")
@unittest.skipIf(separate_uid_missing(), separate_uid_missing())
class SeparateUidTests(unittest.TestCase):
    """SANDBOX_SEPARATE_UID=1: the game runs as a subordinate uid of its own."""
    reclaim = SecurityTests.reclaim
    cli = SecurityTests.cli
    run_guest = SecurityTests.run_guest
    launch_named = SecurityTests.launch_named
    attach = SecurityTests.attach

    def setUp(self):
        SecurityTests.setUp(self)
        self.env["SANDBOX_SEPARATE_UID"] = "1"

    test_host_x11_game_reads_the_authority = SecurityTests.test_host_x11_game_reads_the_authority
    etc_keep = SecurityTests.etc_keep
    test_etc_holds_only_what_games_need = SecurityTests.test_etc_holds_only_what_games_need
    test_attached_programs_see_the_same_etc = SecurityTests.test_attached_programs_see_the_same_etc

    def sandbox_uid(self, name):
        capture = self.home / "game-sandboxes" / name
        out = subprocess.run([str(repo_path("sandbox-uid")), "ids", str(capture)], env=self.env,
                             capture_output=True, text=True, check=True).stdout.split()
        return int(out[0])

    venus_stub = SecurityTests.venus_stub
    running_uid = SecurityTests.running_uid
    bwrap_stand_in = SecurityTests.bwrap_stand_in
    start_launch = SecurityTests.start_launch
    assert_gone = SecurityTests.assert_gone
    test_sandbox_ends_with_a_parent_killed_before_bwrap_starts = \
        SecurityTests.test_sandbox_ends_with_a_parent_killed_before_bwrap_starts
    test_no_sandbox_starts_for_a_launcher_killed_before_it = \
        SecurityTests.test_no_sandbox_starts_for_a_launcher_killed_before_it

    def test_a_launch_killed_while_it_hands_files_over_leaves_them_ours(self):
        # What it had already given the sandbox's user, without the entries
        # that let us in as well, no later launch would have looked at again.
        bindir = self.venus_stub()
        setfacl = bindir / "setfacl"
        home = self.home / "game-sandboxes/cut-short/home"
        home.mkdir(parents=True)
        # The first launch hands everything over, a later one what is new.
        for name in ("there-before", "moved-in"):
            with self.subTest(name=name):
                source = self.base / name
                source.write_text("ours")
                source.chmod(0o600)
                moved = home / name
                source.rename(moved)
                # What sandbox-uid runs; the launcher has uses for it too.
                setfacl.write_text('#!/bin/sh\n'
                                   'case " $* " in *" u:0:rwX,"*) kill -9 $PPID; exit 1 ;; esac\n'
                                   'exec /usr/bin/setfacl "$@"\n')
                setfacl.chmod(0o755)
                result = self.cli("--headless", "--name", "cut-short", self.game, "/bin/true",
                                  check=False)
                self.assertNotEqual(result.returncode, 0)
                moved.write_text("still ours")
                setfacl.unlink()
                self.cli("--headless", "--name", "cut-short", self.game,
                         "/bin/sh", "-c", f'echo theirs >> "$HOME/{name}"')
                self.assertEqual(moved.stat().st_uid, self.sandbox_uid("cut-short"))
                self.assertEqual(moved.read_text(), "still ourstheirs\n")
                moved.write_text("ours again")

    def test_launch_ends_with_its_launcher_while_it_hands_files_over(self):
        # Not only once it has the sandbox's uid: a large capture takes time.
        setfacl = self.venus_stub() / "setfacl"
        setfacl.write_text('#!/bin/sh\n'
                           'case " $* " in *" u:0:rwX,"*)\n'
                           '    echo "sharing $PPID"\n'
                           '    while [ -d "/proc/$PPID" ]; do sleep 0.02; done; exit 1 ;;\n'
                           'esac\n'
                           'exec /usr/bin/setfacl "$@"\n')
        setfacl.chmod(0o755)
        proc = self.start_launch("sharing")
        said = proc.stdout.readline().split()
        self.assertEqual(said[:1], ["sharing"])
        proc.kill()
        proc.wait(timeout=10)
        self.assert_gone(int(said[1]))

    save_prefs = SecurityTests.save_prefs
    launch_marked = SecurityTests.launch_marked
    renpy_windows_release = SecurityTests.renpy_windows_release
    renpy_sdk = SecurityTests.renpy_sdk

    def test_renpy_proton_saves_closed_to_us_are_still_shown(self):
        # A game under a uid of its own may close its folders to us: they are
        # taken back to be looked into, not passed over.
        def close(roaming):
            capture = roaming.parents[6]
            subprocess.run([str(repo_path("sandbox-uid")), "index", str(capture)],
                           env=self.env, check=True, capture_output=True, timeout=30)
            subprocess.run([str(repo_path("sandbox-uid")), "run", str(capture), "--", "sh", "-ec",
                            f'chown -R {os.getuid()}:{os.getgid()} "$1"; chmod 0700 "$1"',
                            "sh", str(roaming)], env=self.env, check=True, timeout=30)
            self.assertFalse(os.access(roaming, os.X_OK))
        SecurityTests.test_renpy_reads_and_writes_the_proton_runs_saves(self, close)

    def test_saved_backend_overrides_environment_and_can_be_disabled(self):
        self.save_prefs(None, "separate_uid=1\n")
        self.env["SANDBOX_SEPARATE_UID"] = "0"
        self.run_guest('printf save > "$HOME/save"')
        capture = self.home / "game-sandboxes/game"
        self.assertTrue((capture / "uid").exists())
        self.assertNotEqual((capture / "home/save").stat().st_uid, os.getuid())
        self.save_prefs("game", "separate_uid=0\n")
        self.env["SANDBOX_SEPARATE_UID"] = "1"
        result = self.run_guest('cat "$HOME/save"')
        self.assertIn("runs as you from now on", result.stderr)
        self.assertNotIn("SANDBOX_SEPARATE_UID=", result.stderr)
        self.assertFalse((capture / "uid").exists())
        self.assertEqual((capture / "home/save").stat().st_uid, os.getuid())

    def test_host_x11_socket_is_open_to_this_sandbox_alone_while_it_runs(self):
        folder = Path("/tmp/.X11-unix")
        if not os.access(folder, os.W_OK | os.X_OK):
            self.skipTest("cannot make a socket in /tmp/.X11-unix")
        number = next(n for n in range(700, 900) if not os.path.lexists(folder / f"X{n}"))
        path = folder / f"X{number}"

        def entries():
            acl = subprocess.run(["getfacl", "-cnp", str(path)], capture_output=True,
                                 text=True, check=True).stdout
            return re.findall(r"(?m)^(?:user|group):[^:]+:.*$", acl)

        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(path))
            self.addCleanup(path.unlink)
            path.chmod(0o700)
            server.listen()
            server.settimeout(15)
            self.env["DISPLAY"] = f":{number}"
            script = f"""
import socket
with socket.socket(socket.AF_UNIX) as client:
    client.connect("/run/sandbox-host-x11/X{number}")
    client.recv(1)
"""
            with subprocess.Popen([str(repo_path("sandbox-game")), "--host-x11", str(self.game),
                                   "/usr/bin/python3", "-c", script],
                                  env=self.env, stderr=subprocess.PIPE, text=True) as proc:
                try:
                    try:
                        connection = server.accept()[0]
                    except TimeoutError:
                        proc.terminate()
                        self.fail(proc.communicate(timeout=10)[1])
                    with connection:
                        name = self.cli("--print-name", self.game).stdout.strip()
                        self.assertEqual(entries(), [f"user:{self.sandbox_uid(name)}:rw-"])
                    _, stderr = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, 0, stderr)
                finally:
                    if proc.poll() is None:
                        proc.kill()
            self.assertEqual(entries(), [])

    def test_requirements_hold_under_a_uid_of_its_own(self):
        # Without the sandbox sound server a uid of its own gets no sound at
        # all, which is what "audio" asks; log mode still contradicts "seccomp".
        self.save_prefs("uid-req", "require=audio,seccomp\n")
        result, ran = self.launch_marked("uid-req", "--headless")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(ran)
        result, ran = self.launch_marked("uid-req", "--headless",
                                         env={**self.env, "SANDBOX_SECCOMP": "log"})
        self.assertFalse(ran)
        # Switching back to running as you keeps the saved requirement, which
        # then cannot be met without that server.
        result, ran = self.launch_marked("uid-req", "--headless",
                                         env={**self.env, "SANDBOX_SEPARATE_UID": "0"})
        self.assertFalse(ran)
        self.assertIn("audio: no playback-only", result.stderr)

    def test_forget_does_not_allocate_a_uid(self):
        capture = self.home / "game-sandboxes" / "no-uid"
        capture.mkdir(parents=True)
        result = subprocess.run([str(repo_path("sandbox-uid")), "forget", str(capture)],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has no uid of its own", result.stderr)
        self.assertFalse((capture / "uid").exists())

    def test_switch_keeps_the_uid_if_acl_cleanup_fails(self):
        self.run_guest('mkdir -p "$HOME/closed"; printf save > "$HOME/closed/save"')
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        # If forget() fails, sandbox-game must keep CAP/uid rather than handing
        # the uid back to the pool with stale ACLs still on the capture.
        scripts = self.base / "failing-forget"
        scripts.mkdir()
        for item in ("sandbox-game", "sandbox-game-lib", "sandbox-seccomp", "sandbox-landlock"):
            shutil.copy2(repo_path(item), scripts / item)
        wrapper = scripts / "sandbox-uid"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = forget ]; then\n'
            '    echo "sandbox-uid: could not remove the sandbox\'s ACL entries" >&2\n'
            '    exit 1\n'
            'fi\n'
            f'exec {str(repo_path("sandbox-uid"))!r} "$@"\n')
        wrapper.chmod(0o755)
        result = subprocess.run(
            [str(scripts / "sandbox-game"), "--headless", str(self.game), "/bin/true"],
            env={**self.env, "SANDBOX_SEPARATE_UID": "0"},
            capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not remove the sandbox's ACL entries", result.stderr)
        self.assertTrue((capture / "uid").exists())
        # An owned 000 directory left by the game does not stop a real switch.
        closed = capture / "home" / "closed"
        closed.chmod(0)
        try:
            self.env["SANDBOX_SEPARATE_UID"] = "0"
            result = self.cli("--headless", self.game, "/bin/true", check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((capture / "uid").exists())
        finally:
            if closed.exists():
                closed.chmod(0o700)

    def test_game_runs_as_a_user_of_its_own(self):
        (self.game / "original").write_text("original")
        secret = self.base / "secret"
        secret.write_text("private")
        secret.chmod(0o600)
        # A file of ours that reaches the game anyway -- here bound in on
        # purpose, standing in for a slip in the mounts -- is still ours alone.
        result = self.run_guest(
            'id -u; ! cat /mnt-secret 2>/dev/null; '
            'printf changed > /game/original; mkdir /game/new; printf save > "$HOME/save"',
            "--ro", str(secret), "/mnt-secret")
        self.assertEqual(result.stdout.split(), [str(os.getuid())])
        name = self.cli("--print-name", self.game).stdout.strip()
        uid = self.sandbox_uid(name)
        self.assertNotEqual(uid, os.getuid())
        capture = self.home / "game-sandboxes" / name
        for f in ("home/save", "overlay/rw/original", "overlay/rw/new"):
            self.assertEqual((capture / f).stat().st_uid, uid, f)
        self.assertEqual((capture / "overlay/rw" / "original").read_text(), "changed")
        self.assertEqual((self.game / "original").read_text(), "original")
        self.assertFalse((self.game / "new").exists())
        # Nothing of ours was opened up to let it through: no ACL entries on
        # the folders on the way, the game's own included.
        for path in (self.base, self.home, self.game, self.game / "original"):
            acl = subprocess.run(["getfacl", "-cp", str(path)], capture_output=True,
                                 text=True, check=True).stdout
            self.assertNotRegex(acl, r"(?m)^(user|group):[^:]+:", path)

    def test_game_can_reopen_its_output_and_write_its_hosts_file(self):
        out = self.base / "out"
        with out.open("w") as f:
            rc = subprocess.run(
                [str(repo_path("sandbox-game")), "--headless", "--hosts-writable", str(self.game),
                 "/bin/sh", "-ec", "echo 192.0.2.1 x.example >> /etc/hosts; "
                 "echo reopened > /dev/stdout"],
                env=self.env, stdout=f, stderr=subprocess.DEVNULL, timeout=15).returncode
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_text(), "reopened\n")

    def test_stop_list_attach_and_delete(self):
        name = "uid-" + self.base.name
        self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        listed = self.cli("--list").stdout
        self.assertRegex(listed, rf"{name}.*running")
        result = self.attach(name, "--exec", "--", "/bin/sh", "-c",
                             'id -u; printf attached > "$HOME/attached"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [str(os.getuid())])
        capture = self.home / "game-sandboxes" / name
        self.assertEqual((capture / "home" / "attached").stat().st_uid, self.sandbox_uid(name))
        self.assertIn(f"stopped {name}", self.cli("--stop", name).stdout)
        self.assertNotRegex(self.cli("--list").stdout, rf"{name}.*running")
        self.cli("--delete", name)
        self.assertFalse(capture.exists())

    def test_turning_it_off_gives_the_capture_back(self):
        self.run_guest('printf save > "$HOME/save"')
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        uid = self.sandbox_uid(name)
        self.assertEqual((capture / "home" / "save").stat().st_uid, uid)
        # Started from somewhere the variable does not reach: still its own uid.
        del self.env["SANDBOX_SEPARATE_UID"]
        self.run_guest('printf again >> "$HOME/save"')
        self.assertEqual((capture / "home" / "save").stat().st_uid, uid)
        self.env["SANDBOX_SEPARATE_UID"] = "0"
        result = self.run_guest('printf more >> "$HOME/save"')
        self.assertIn("runs as you from now on", result.stderr)
        self.assertEqual((capture / "home" / "save").read_text(), "saveagainmore")
        self.assertEqual({p.lstat().st_uid for p in capture.rglob("*")}, {os.getuid()})
        self.assertFalse((capture / "uid").exists())
        del self.env["SANDBOX_SEPARATE_UID"]
        self.run_guest("true")
        self.assertEqual((capture / "home" / "save").stat().st_uid, os.getuid())

    def test_the_capture_stays_the_sandboxes_between_runs(self):
        # Not given back and handed over again at each launch: no pass over
        # every file, which a large Wine prefix makes slow.
        self.run_guest('printf save > "$HOME/save"')
        name = self.cli("--print-name", self.game).stdout.strip()
        save = self.home / "game-sandboxes" / name / "home" / "save"
        before = save.stat()
        self.run_guest("true")
        self.assertEqual((save.stat().st_uid, save.stat().st_ctime_ns),
                         (before.st_uid, before.st_ctime_ns))

    def test_its_files_can_be_edited_by_hand_while_it_runs(self):
        (self.game / "sv").mkdir()
        (self.game / "sv" / "shipped").write_text("shipped")
        name = "edit-" + self.base.name
        capture = self.home / "game-sandboxes" / name
        rw = capture / "overlay/rw"
        # Games save in place, and from a loop: this one until told to stop.
        proc = self.launch_named(name, "/bin/sh", "-c",
            'printf save > "$HOME/save"; printf slot > /game/sv/slot1; '
            'printf more >> /game/sv/shipped; echo ready; '
            'until [ -e "$HOME/done" ]; do sleep 0.05; done; '
            'printf 1 >> /game/sv/slot1; printf 2 >> /game/sv/added; printf 3 >> "$HOME/save"')
        uid = self.sandbox_uid(name)
        # Its files are the sandbox's, and still open to us -- also in a
        # folder the game came with and one of its files, copied up with the
        # install's permissions.
        self.assertEqual((rw / "sv" / "slot1").stat().st_uid, uid)
        shipped = rw / "sv" / "shipped"
        for _ in range(100):                # opened to us beside the game
            if os.access(shipped, os.W_OK) and os.access(shipped.parent, os.W_OK):
                break
            time.sleep(0.05)
        with shipped.open("a") as f:
            f.write("-edited")
        # The home is live; the game's folder through --put, into the file a
        # host path names or into a folder.
        with (capture / "home" / "save").open("a") as f:
            f.write("-edited")
        edited, added = self.base / "slot1", self.base / "added"
        edited.write_text("put")
        added.write_text("added")
        for args in ((edited, rw / "sv" / "slot1"), (added, "/game/sv/")):
            result = self.attach(name, "--put", *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        (capture / "home" / "done").touch()
        proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual((rw / "sv" / "slot1").read_text(), "put1")
        self.assertEqual((rw / "sv" / "added").read_text(), "added2")
        self.assertEqual((capture / "home" / "save").read_text(), "save-edited3")
        for f in ("sv/slot1", "sv/added"):
            self.assertEqual((rw / f).stat().st_uid, uid, f)
            self.assertTrue(os.access(rw / f, os.W_OK), f)
        # Straight in overlay/rw/, between runs: replaced as an editor does, and a
        # file moved in from elsewhere, which is handed over at the launch.
        tmp = rw / "sv" / ".slot1.tmp"
        tmp.write_text("edited")
        tmp.replace(rw / "sv" / "slot1")
        moved = self.base / "moved"
        moved.write_text("moved")
        moved.replace(capture / "home" / "moved")
        result = self.run_guest('cat /game/sv/shipped; printf 4 >> /game/sv/slot1; '
                                'printf 5 >> "$HOME/moved"', "--name", name)
        self.assertEqual(result.stdout, "shippedmore-edited")
        self.assertEqual((rw / "sv" / "slot1").read_text(), "edited4")
        self.assertEqual((capture / "home" / "moved").stat().st_uid, uid)
        self.assertEqual((capture / "home" / "moved").read_text(), "moved5")
        with (capture / "home" / "moved").open("a") as f:
            f.write("-edited")

    def test_its_own_changes_reach_the_sandboxes_files(self):
        # An executable copy in overlay/rw/, made by sandbox-game: the capture comes
        # back to us for it, and goes to the sandbox again for the game.
        self.run_guest('printf save > "$HOME/save"')
        name = self.cli("--print-name", self.game).stdout.strip()
        uid, capture = self.sandbox_uid(name), self.home / "game-sandboxes" / name
        (self.game / "bin").mkdir()
        shutil.copyfile("/bin/true", self.game / "bin" / "Game")
        self.cli("--headless", self.game, "/game/bin/Game")
        self.assertTrue((capture / "overlay/rw" / "bin" / "Game").stat().st_mode & 0o100)
        for f in ("home/save", "overlay/rw/bin", "overlay/rw/bin/Game"):
            self.assertEqual((capture / f).stat().st_uid, uid, f)

    def test_damaged_registry_is_put_back_after_the_run(self):
        proton = self.base / "proton"
        proton.mkdir()
        def launch(script):
            (proton / "proton").write_text("#!/bin/sh\n" + script)
            (proton / "proton").chmod(0o755)
            return self.cli("--headless", "--proton=" + str(proton), "--name", "registry",
                            self.game, "/game/game.exe")
        pfx = self.home / "game-sandboxes" / "registry" / "compat" / "pfx"
        whole = "WINE REGISTRY Version 2\n;; user.reg\n"
        launch("mkdir -p /compat/pfx\n"
               'for f in system user userdef; do printf "WINE REGISTRY Version 2\\n;; %s.reg\\n" $f'
               " > /compat/pfx/$f.reg; done\n")
        # Emptied as the game ends, as a crash right after a save leaves it.
        result = launch(": > /compat/pfx/user.reg\n")
        self.assertIn("user.reg was damaged", result.stderr)
        self.assertEqual((pfx / "user.reg").read_text(), whole)

    def test_a_link_into_a_closed_folder_is_followed(self):
        # Bound in through a link from an open folder, it leads into one the
        # sandbox's user may not enter (the test's 0700 folder, like a home).
        shared = self.base / "shared"
        shared.mkdir()
        (shared / "data").write_text("seen")
        open_dir = Path(tempfile.mkdtemp(prefix="sandbox-uid-test-"))
        self.addCleanup(shutil.rmtree, open_dir)
        open_dir.chmod(0o755)
        (open_dir / "link").symlink_to(shared)
        result = self.run_guest("cat /mnt-data/data", "--ro", str(open_dir / "link"), "/mnt-data")
        self.assertEqual(result.stdout, "seen")

    def test_a_game_folder_open_to_us_alone_is_refused(self):
        (self.game / "data").write_text("data")
        for closed, mode in ((self.game, 0o700), (self.game / "data", 0o600)):
            with self.subTest(closed=closed.name):
                closed.chmod(mode)
                result = self.cli("--headless", self.game, "/bin/true", check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"cannot read {closed}", result.stderr)
                closed.chmod(0o755 if closed.is_dir() else 0o644)

    def test_a_try_bind_that_leads_nowhere_is_left_out(self):
        capture = self.home / "game-sandboxes" / "nowhere"
        capture.mkdir(parents=True)
        link = self.base / "dangling"
        link.symlink_to(self.base / "missing")
        result = subprocess.run(
            [str(repo_path("sandbox-uid")), "launch", str(capture), "--", shutil.which("bwrap"),
             "--ro-bind", "/", "/", "--ro-bind-try", str(link), "/mnt", "--", "/bin/true"],
            env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_two_sandboxes_get_two_users(self):
        other = self.base / "games" / "Other"
        other.mkdir()
        self.run_guest("true")
        self.cli("--headless", other, "/bin/true")
        names = [self.cli("--print-name", g).stdout.strip() for g in (self.game, other)]
        uids = [self.sandbox_uid(n) for n in names]
        self.assertNotEqual(uids[0], uids[1])

    def test_network_still_works(self):
        # pasta's interface, in the game's own network namespace.
        result = self.run_guest("grep -v -e 'lo:' -e '|' /proc/net/dev", "--net")
        self.assertEqual(result.returncode, 0, result.stderr)


def systemd_backend():
    """Why the systemd backend cannot run here, or None."""
    result = subprocess.run([str(repo_path("sandbox-uid")), "managed-available"],
                            capture_output=True, text=True)
    return result.stderr.strip() or None if result.returncode else None


@takes_turns("systemd-nsresourced")
@unittest.skipIf(systemd_backend(), systemd_backend())
class SystemdBackendTests(unittest.TestCase):
    """SANDBOX_SEPARATE_UID=systemd: a transient uid of systemd-nsresourced's,
    the capture idmapped by systemd-mountfsd and still ours on disk."""
    reclaim = SecurityTests.reclaim
    cli = SecurityTests.cli
    run_guest = SecurityTests.run_guest
    launch_named = SecurityTests.launch_named
    attach = SecurityTests.attach

    def setUp(self):
        SecurityTests.setUp(self)
        self.env["SANDBOX_SEPARATE_UID"] = "systemd"

    def test_saved_backend_overrides_environment_and_can_be_disabled(self):
        SecurityTests.save_prefs(self, None, "separate_uid=systemd\n")
        self.env["SANDBOX_SEPARATE_UID"] = "0"
        self.run_guest('printf save > "$HOME/save"')
        capture = self.home / "game-sandboxes/game"
        self.assertEqual((capture / "managed-uid").read_text().strip(), "1")
        SecurityTests.save_prefs(self, "game", "separate_uid=0\n")
        self.env["SANDBOX_SEPARATE_UID"] = "systemd"
        result = self.run_guest('cat "$HOME/save"')
        self.assertEqual(result.stdout, "save")
        self.assertIn("no longer runs under the systemd backend", result.stderr)
        self.assertNotIn("SANDBOX_SEPARATE_UID=", result.stderr)
        self.assertFalse((capture / "managed-uid").exists())
        self.assertEqual((capture / "home/save").stat().st_uid, os.getuid())

    # sandbox-attach and capture upkeep as for the other backends.
    test_attach_uses_target_root_and_cwd = SecurityTests.test_attach_uses_target_root_and_cwd
    test_attached_programs_take_nothing_from_the_game = \
        SecurityTests.test_attached_programs_take_nothing_from_the_game
    test_attached_programs_live_above_the_game = \
        SecurityTests.test_attached_programs_live_above_the_game
    test_game_cannot_use_the_attach_socket = SecurityTests.test_game_cannot_use_the_attach_socket
    test_attach_runs_a_terminal_and_passes_the_exit_status_on = \
        SecurityTests.test_attach_runs_a_terminal_and_passes_the_exit_status_on
    test_attach_puts_a_file_where_the_running_game_sees_it = \
        SecurityTests.test_attach_puts_a_file_where_the_running_game_sees_it
    test_attach_cannot_be_steered_into_another_sandbox = \
        SecurityTests.test_attach_cannot_be_steered_into_another_sandbox
    test_list_reset_install_and_delete = SecurityTests.test_list_reset_install_and_delete
    test_host_x11_game_reads_the_authority = SecurityTests.test_host_x11_game_reads_the_authority
    etc_keep = SecurityTests.etc_keep
    test_etc_holds_only_what_games_need = SecurityTests.test_etc_holds_only_what_games_need
    test_attached_programs_see_the_same_etc = SecurityTests.test_attached_programs_see_the_same_etc

    def test_attached_programs_run_as_the_game_without_our_groups(self):
        name = "attach-ids-" + self.base.name
        self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        result = self.attach(name, "--exec", "--", "/bin/sh", "-c",
                             'id -u; id -G; printf x > "$HOME/attached"')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [str(os.getuid()), str(os.getgid())])
        capture = self.home / "game-sandboxes" / name
        self.assertEqual((capture / "home" / "attached").stat().st_uid, os.getuid())
        self.cli("--stop", name)

    def test_overlay_paths_are_literal(self):
        name = "back\\slash \\, comma,colon:"
        self.home = self.base / name / "home"
        self.game = self.base / name / "game"
        for folder in (self.home, self.game):
            folder.mkdir(parents=True)
        self.env["HOME"] = str(self.home)
        (self.game / "asset").write_text("original")
        script = 'cat /game/asset; printf changed > /game/asset'
        for expected in ("original", "changed"):
            result = self.cli("--headless", "--name", "literal", self.game, "/bin/sh", "-ec", script)
            self.assertEqual(result.stdout, expected)
        self.assertEqual((self.game / "asset").read_text(), "original")
        self.assertEqual((self.home / "game-sandboxes/literal/overlay/rw/asset").read_text(), "changed")

    def test_sandbox_uid_run_is_just_the_command(self):
        self.run_guest("true")
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        result = subprocess.run([str(repo_path("sandbox-uid")), "run", str(capture), "--", "id", "-u"],
                                env=self.env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.stdout.strip(), str(os.getuid()), result.stderr)

    def test_repeated_launches_and_stops_release_the_managed_namespace(self):
        registry = Path('/run/systemd/nsresource/registry')
        if not registry.is_dir():
            self.skipTest('nsresourced registry is unavailable')
        name = 'cycles-' + self.base.name
        capture = self.home / 'game-sandboxes' / name
        for cycle in range(6):
            with self.subTest(cycle=cycle):
                before = set(registry.glob('i*.userns'))
                if cycle % 2:
                    proc = self.launch_named(name, '/bin/sh', '-ec',
                                             'printf x >> "$HOME/save"; echo ready; exec sleep 30')
                    self.cli('--stop', name)
                    proc.communicate(timeout=15)
                else:
                    self.cli('--headless', '--name', name, self.game,
                             '/bin/sh', '-ec', 'printf x >> "$HOME/save"')
                # The record goes with the game, so the registry is compared
                # with what it held before.
                self.assertFalse((capture / '.managed-userns').exists())
                deadline = time.monotonic() + 3
                while set(registry.glob('i*.userns')) - before \
                        and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertEqual(set(registry.glob('i*.userns')) - before, set(),
                                 'namespace allocation survived game exit')
                self.assertEqual((capture / 'home/save').read_text(), 'x' * (cycle + 1))
                self.assertFalse((capture / 'overlay/work/work').exists())

    def test_managed_namespace_cannot_write_where_it_was_not_given(self):
        # nsresourced's BPF restriction, not file permissions, keeps a managed
        # namespace to the mounts it was given. Nothing else fails without it:
        # an unattached restriction (from a service policy refusing it, say)
        # leaves every launch working. Under /var/tmp, since another uid
        # must reach the folder: file permissions refuse with EACCES, the
        # restriction with EPERM.
        shared = Path(tempfile.mkdtemp(prefix='sandbox-restrict-', dir='/var/tmp'))
        self.addCleanup(shutil.rmtree, shared, ignore_errors=True)
        shared.chmod(0o1777)
        result = subprocess.run([sys.executable, '-I', '-c', r'''
import ctypes, errno, os, sys
from importlib.machinery import SourceFileLoader
import importlib.util
loader = SourceFileLoader("sandbox_uid", sys.argv[1])
uid = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(uid)
ns = uid.managed_namespace(f"restrict{os.getpid()}")
if ctypes.CDLL(None, use_errno=True).setns(ns, 0x10000000) != 0:
    sys.exit("setns failed")
os.setresgid(0, 0, 0)
os.setresuid(0, 0, 0)
try:
    os.close(os.open(os.path.join(sys.argv[2], "x"), os.O_CREAT | os.O_WRONLY, 0o644))
except OSError as error:
    print(errno.errorcode[error.errno])
else:
    print("created")
''', str(repo_path('sandbox-uid')), str(shared)], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.strip(), 'EPERM', result.stderr)
        self.assertEqual(list(shared.iterdir()), [])

    def test_public_game_owned_by_another_user(self):
        source = os.environ.get('SANDBOX_TEST_FOREIGN_GAME')
        if not source:
            self.skipTest('needs the root-created foreign-owned game fixture')
        source = Path(source)
        self.assertNotEqual(source.stat().st_uid, os.getuid())
        original = source / 'original'
        self.assertNotEqual(original.stat().st_uid, os.getuid())
        result = self.cli('--headless', '--name', 'foreign-game', source, 'python3', '-c', '''
import errno, json, os
from pathlib import Path
original = Path('/game/original')
before = original.read_text()
try:
    original.write_text('bad')
except PermissionError:
    pass
else:
    raise RuntimeError('foreign read-only file unexpectedly writable')
Path('/game/replacement').write_text('changed')
replacement_errno = None
try:
    os.replace('/game/replacement', original)
except OSError as error:
    # Unmapped lower ownership may prevent copy-up/whiteout. Other errors
    # must fail the check rather than being hidden as unsupported ownership.
    assert error.errno == errno.EOVERFLOW, error
    replacement_errno = error.errno
Path('/game/created').write_text('fresh')
(Path.home() / 'save').write_text('save')
print(json.dumps([before, original.read_text(), replacement_errno,
                  Path('/game/created').read_text(), (Path.home() / 'save').read_text()]))
''')
        before, after, error, fresh, save = json.loads(result.stdout)
        self.assertEqual(before, 'foreign original')
        self.assertEqual(after, 'changed' if error is None else 'foreign original')
        self.assertEqual([fresh, save], ['fresh', 'save'])
        self.assertEqual(original.read_text(), 'foreign original')
        result = self.cli('--headless', '--ro', source / 'closed', '/denied',
                          self.game, '/bin/true', check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('cannot reach', result.stderr)

    def test_concurrent_captures_keep_their_overlays_and_saves_separate(self):
        (self.game / 'original').write_text('host')
        names = ['capture-a-' + self.base.name, 'capture-b-' + self.base.name]
        procs = []
        for name, value in zip(names, ('alpha', 'beta')):
            procs.append(self.launch_named(name, '/bin/sh', '-ec',
                         f'printf {value} > /game/original; printf {value} > "$HOME/save"; '
                         'echo ready; exec sleep 30'))
        try:
            for name, value in zip(names, ('alpha', 'beta')):
                result = self.attach(name, '--exec', '--', '/bin/sh', '-ec',
                                     'cat /game/original; echo; cat "$HOME/save"')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.split(), [value, value])
            self.cli('--stop', names[0])
            procs[0].communicate(timeout=15)
            self.assertRegex(self.cli('--list').stdout, names[1] + r'.*running')
            result = self.attach(names[1], '--exec', '--', 'cat', '/game/original')
            self.assertEqual(result.stdout, 'beta', result.stderr)
            self.assertEqual((self.game / 'original').read_text(), 'host')
        finally:
            for name, proc in zip(names, procs):
                self.cli('--stop', name, check=False)
                proc.communicate(timeout=15)
        for name, value in zip(names, ('alpha', 'beta')):
            result = self.cli('--headless', '--name', name, self.game,
                              '/bin/sh', '-ec', 'cat /game/original; echo; cat "$HOME/save"')
            self.assertEqual(result.stdout.split(), [value, value])

    def test_game_runs_as_a_transient_user_and_its_files_stay_ours(self):
        (self.game / "original").write_text("original")
        (self.game / "gone").write_text("gone")
        (self.game / "dir").mkdir()
        (self.game / "dir" / "old").write_text("old")
        name = "nsres-" + self.base.name
        script = ('printf changed > /game/original; rm /game/gone; '
                  'rm -r /game/dir; mkdir /game/dir; printf new > /game/dir/new; '
                  'printf save > "$HOME/save"; echo ready; exec sleep 30.25')
        proc = self.launch_named(name, "/bin/sh", "-ec", script)
        uids = [self.running_uid("sleep", "30.25")]
        self.cli("--stop", name)
        proc.communicate(timeout=15)
        proc = self.launch_named(name, "/bin/sh", "-ec", 'echo ready; cat /game/original; echo; '
                                 'ls /game/dir; test ! -e /game/gone; exec sleep 30.5')
        uids.append(self.running_uid("sleep", "30.5"))
        self.cli("--stop", name)
        out, _ = proc.communicate(timeout=15)
        self.assertEqual(out.split(), ["changed", "new"])
        # Each launch its own uid, of the service's range, never ours.
        for uid in uids:
            self.assertIn(uid, range(0x80000, 0x70000000))
        self.assertNotEqual(uids[0], uids[1])
        capture = self.home / "game-sandboxes" / name
        self.assertEqual({p.lstat().st_uid for p in capture.rglob("*")}, {os.getuid()})
        self.assertEqual((capture / "home" / "save").read_text(), "save")
        self.assertEqual((self.game / "original").read_text(), "original")
        self.assertTrue((capture / "managed-uid").exists())
        self.assertFalse((capture / "overlay/work/work").exists())
        # Nothing of ours was opened up to let it through.
        for path in (self.base, self.home, self.game, self.game / "original"):
            acl = subprocess.run(["getfacl", "-cp", str(path)], capture_output=True,
                                 text=True, check=True).stdout
            self.assertNotRegex(acl, r"(?m)^(user|group):[^:]+:", path)

    def test_game_sees_only_its_own_ids_and_no_setup_descriptors(self):
        result = self.run_guest('id -u; id -G; ls /proc/self/fd; '
                                'grep -E "^(CapEff|Seccomp):" /proc/self/status')
        lines = result.stdout.split("\n")
        self.assertEqual(lines[0], str(os.getuid()))
        self.assertEqual(lines[1], str(os.getgid()))
        self.assertEqual(lines[2:6], ["0", "1", "2", "3"])
        self.assertIn("CapEff:\t0000000000000000", result.stdout)
        self.assertIn("Seccomp:\t2", result.stdout)

    def test_game_can_reopen_its_output(self):
        out = self.base / "out"
        with out.open("w") as f:
            rc = subprocess.run(
                [str(repo_path("sandbox-game")), "--headless", str(self.game),
                 "/bin/sh", "-ec", "echo reopened > /dev/stdout"],
                env=self.env, stdout=f, stderr=subprocess.DEVNULL, timeout=15).returncode
        self.assertEqual(rc, 0)
        self.assertEqual(out.read_text(), "reopened\n")

    def test_switching_backends_keeps_the_capture(self):
        (self.game / "dir").mkdir()
        (self.game / "dir" / "old").write_text("old")
        name = self.cli("--print-name", self.game).stdout.strip()
        capture = self.home / "game-sandboxes" / name
        # Each with what the switch to it says. The first to run replaces the
        # folder: under a subordinate uid through fuse-overlayfs, whose mark
        # for that the kernel's overlayfs does not read.
        steps = [("systemd", None)] if separate_uid_missing() else [
            ("1", None), ("systemd", "no longer runs as a subordinate uid")]
        steps += [(None, None),
                  ("0", "no longer runs under the systemd backend"), ("systemd", None)]
        self.env["SANDBOX_SEPARATE_UID"] = steps[0][0]
        self.run_guest('rm -r /game/dir; mkdir /game/dir; printf new > /game/dir/new; '
                       'printf save > "$HOME/save"')
        for value, said in steps[1:]:
            with self.subTest(value=value):
                if value is None:
                    del self.env["SANDBOX_SEPARATE_UID"]
                else:
                    self.env["SANDBOX_SEPARATE_UID"] = value
                result = self.run_guest('ls /game/dir; cat "$HOME/save"')
                self.assertEqual(result.stdout.split(), ["new", "save"])
                if said:
                    self.assertIn(said, result.stderr)
                self.assertEqual({p.lstat().st_uid for p in capture.rglob("*")},
                                 {os.getuid()})
                self.assertFalse((capture / "uid").exists())
                self.assertEqual((capture / "managed-uid").exists(), value != "0")
                # Nor do ACL entries for the subordinate uid stay behind.
                named = set()
                for path in [capture, *capture.rglob("*")]:
                    if path.is_symlink():
                        continue
                    for attr in ("system.posix_acl_access", "system.posix_acl_default"):
                        try:
                            data = os.getxattr(path, attr)
                        except OSError:
                            continue
                        named |= {i for tag, _, i in struct.iter_unpack("<HHI", data[4:])
                                  if tag == 2}
                self.assertLessEqual(named, {os.getuid()})

    def test_a_source_it_cannot_reach_is_refused(self):
        result = self.cli("--headless", "--ro", "/root", "/mnt", self.game, "/bin/true",
                          check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot reach /root", result.stderr)

    # The network as for the other backends, made by sandbox-uid instead.
    test_network_reaches_the_internet_and_nothing_else = \
        SecurityTests.test_network_reaches_the_internet_and_nothing_else
    test_lan_allowances_open_only_what_they_name = \
        SecurityTests.test_lan_allowances_open_only_what_they_name
    test_network_helper_is_named_after_the_game_and_ends_with_it = \
        SecurityTests.test_network_helper_is_named_after_the_game_and_ends_with_it
    test_network_card_keeps_its_address_between_launches = \
        SecurityTests.test_network_card_keeps_its_address_between_launches
    test_standard_input_reaches_the_game_with_and_without_network = \
        SecurityTests.test_standard_input_reaches_the_game_with_and_without_network
    test_network_lets_nothing_in = SecurityTests.test_network_lets_nothing_in
    test_stop_ends_only_the_named_sandbox_and_counts_as_clean = \
        SecurityTests.test_stop_ends_only_the_named_sandbox_and_counts_as_clean

    def test_the_game_cannot_change_its_network(self):
        # Its network namespace is the managed namespace's, not bwrap's: no
        # capability there, even before bwrap drops its own.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        result = self.run_guest('ip=$(command -v ip || echo /usr/sbin/ip); '
                                '"$ip" rule show | grep -c prohibit; '
                                '"$ip" rule del priority 100 && echo removed; '
                                '"$ip" link set lo down && echo down; true', "--net")
        self.assertGreater(int(result.stdout.split()[0]), 0, result.stderr)
        self.assertNotIn("removed", result.stdout)
        self.assertNotIn("down", result.stdout)

    def test_two_games_have_networks_of_their_own(self):
        # Stopping one leaves the other's pasta, and its way out, alone.
        if not shutil.which("pasta"):
            self.skipTest("pasta (package passt) is not installed")
        import time
        dns = ("import socket, struct\n"
               "q = struct.pack('!6H', 7, 0x100, 1, 0, 0, 0) + b'\\x07example\\x03com\\x00'"
               " + struct.pack('!HH', 1, 1)\n"
               "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.settimeout(10)\n"
               "s.sendto(q, ('169.254.1.1', 53)); print('dns', s.recv(512)[:2] == q[:2])\n")
        (self.game / "dns.py").write_text(dns)
        procs = {}
        for name in ("net-a", "net-b"):
            procs[name] = subprocess.Popen(
                [str(repo_path("sandbox-game")), "--headless", "--net", "--name", name, str(self.game),
                 "/bin/sh", "-c", 'echo ready; until [ -e "$HOME/go" ]; do sleep 0.1; done; '
                 'exec python3 /game/dns.py'],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            self.addCleanup(procs[name].kill)
            self.assertEqual(procs[name].stdout.readline().strip(), "ready",
                             procs[name].stderr.read() if procs[name].poll() is not None else "")
        def pastas():
            found = set()
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    found.add(os.path.basename(os.readlink(p / "exe")).split(".")[0])
                except OSError:
                    pass
            return found & {"net-a-pasta", "net-b-pasta"}
        self.assertEqual(pastas(), {"net-a-pasta", "net-b-pasta"})
        self.assertIn("stopped net-a", self.cli("--stop", "net-a").stdout)
        procs["net-a"].communicate(timeout=10)
        time.sleep(0.3)
        self.assertEqual(pastas(), {"net-b-pasta"})
        self.assertRegex(self.cli("--list").stdout, r"net-b.*running")
        (self.home / "game-sandboxes" / "net-b" / "home" / "go").touch()
        out, err = procs["net-b"].communicate(timeout=20)
        self.assertEqual(procs["net-b"].returncode, 0, err)
        self.assertIn("dns True", out)
        time.sleep(0.3)
        self.assertEqual(pastas(), set())

    def test_stop_knows_the_sandbox_by_its_namespace(self):
        # Not by the uid: another namespace of ours from the same service, with
        # a bwrap that names the capture, is not the sandbox.
        name = "own-ns-" + self.base.name
        proc = self.launch_named(name, "/bin/sh", "-c", "echo ready; exec sleep 30")
        record = self.home / "game-sandboxes" / name / ".managed-userns"
        real = record.read_text()
        record.write_text("0 0\n")
        self.assertNotRegex(self.cli("--list").stdout, rf"{name}.*running")
        record.write_text(real)
        self.assertRegex(self.cli("--list").stdout, rf"{name}.*running")
        self.cli("--stop", name)
        proc.communicate(timeout=10)

    venus_stub = SecurityTests.venus_stub

    def test_virtualized_gpu_game_connects_as_the_transient_user(self):
        # The render server runs as us, the game as a uid that is not ours:
        # the socket is the game's own through the idmapped mount of its
        # folder, open to nobody else, and no ACL entry is needed.
        self.venus_stub()
        SecurityTests.save_prefs(self, None, "separate_uid=systemd\n")
        del self.env["SANDBOX_SEPARATE_UID"]
        script = """
import json, os, socket, stat, struct
path = os.environ["VTEST_SOCKET_NAME"]
st = os.lstat(path)
s = socket.socket(socket.AF_UNIX)
s.connect(path)
peer = struct.unpack("3i", s.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
try:
    os.chmod(path, 0o666)
    changed = True
except OSError:
    changed = False
print(json.dumps({"owner": st.st_uid, "mode": stat.S_IMODE(st.st_mode), "peer": peer[1],
                  "folder": os.listdir(os.path.dirname(path)), "changed": changed,
                  "dri": os.path.exists("/dev/dri")}))
"""
        # A new capture, and one that is this backend's already.
        for saved in (True, False):
            with self.subTest(saved=saved):
                if not saved:
                    SecurityTests.save_prefs(self, None, "")
                result = self.cli("--virtual-gpu", "--headless", "--name", "venus", self.game,
                                  "/usr/bin/python3", "-I", "-c", script)
                seen = json.loads(result.stdout)
                self.assertEqual((seen["owner"], seen["mode"]), (os.getuid(), 0o600))
                overflow = int(Path("/proc/sys/kernel/overflowuid").read_text())
                self.assertEqual(seen["peer"], overflow, "the server shares the game's uid")
                self.assertEqual(seen["folder"], ["venus.sock"])
                self.assertFalse(seen["changed"], "the game changed the socket's mode")
                self.assertFalse(seen["dri"])
                self.assertTrue((self.home / "game-sandboxes/venus/managed-uid").exists())
                self.assertFalse((self.runtime / "sandbox-venus").exists())

    running_uid = SeparateUidTests.running_uid
    bwrap_stand_in = SeparateUidTests.bwrap_stand_in
    start_launch = SeparateUidTests.start_launch
    assert_gone = SeparateUidTests.assert_gone
    test_sandbox_ends_with_a_parent_killed_before_bwrap_starts = \
        SeparateUidTests.test_sandbox_ends_with_a_parent_killed_before_bwrap_starts
    test_no_sandbox_starts_for_a_launcher_killed_before_it = \
        SeparateUidTests.test_no_sandbox_starts_for_a_launcher_killed_before_it

    def test_launch_ends_with_its_launcher_while_it_waits_for_its_turn(self):
        # Not only once it has a namespace and every folder: until then it
        # would hold up this user's other launches.
        path = self.runtime / "sandbox-game-nsresourced.lock"

        def has_it_open(process):
            try:
                return any(os.readlink(fd) == str(path) for fd in (process / "fd").iterdir())
            except OSError:
                return False

        with path.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            proc = self.start_launch("waiting")
            deadline = time.monotonic() + 15
            waiting = []
            while not waiting and time.monotonic() < deadline:
                time.sleep(0.05)
                waiting = [int(p.name) for p in Path("/proc").glob("[0-9]*")
                           if "managed-launch" in cmdline(p) and has_it_open(p)]
            self.assertEqual(len(waiting), 1)
            proc.kill()
            proc.wait(timeout=10)
            self.assert_gone(waiting[0])


class InstallScriptTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sandbox-install-test-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.home = self.base / "home"
        self.home.mkdir()
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.env = {**os.environ, "HOME": str(self.home),
                    "XDG_CONFIG_HOME": str(self.home / ".config"),
                    "XDG_DATA_HOME": str(self.home / ".local/share"),
                    "PATH": str(self.bin) + os.pathsep + os.environ["PATH"]}

    def command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)
        return path

    def run_script(self, args=(), env=None):
        return subprocess.run(["bash", "-s", "--", *args],
                              input=(ROOT / "install.sh").read_text(), text=True,
                              env={**self.env, **(env or {})}, cwd=self.base,
                              capture_output=True, timeout=30)

    def test_piped_download_uses_https_and_drops_archive_ownership(self):
        if os.geteuid() == 0:
            self.skipTest("the per-user install refuses root")
        curl_log, tar_log = self.base / "curl.args", self.base / "tar.args"
        self.command("curl", 'printf "%s\\n" "$@" > "$CURL_LOG"')
        self.command("tar", 'printf "%s\\n" "$@" > "$TAR_LOG"; exit 1')
        result = self.run_script(env={"CURL_LOG": str(curl_log), "TAR_LOG": str(tar_log)})
        self.assertNotEqual(result.returncode, 0)
        curl_args = curl_log.read_text().splitlines()
        self.assertIn("--proto", curl_args)
        self.assertEqual(curl_args[curl_args.index("--proto") + 1], "=https")
        self.assertIn("--tlsv1.2", curl_args)
        self.assertIn("--no-same-owner", tar_log.read_text().splitlines())

    def test_per_user_modes_refuse_to_run_as_root(self):
        self.command("id", "printf '0\\n'")
        for args in ((), ("--restrict-audio",), ("--uninstall",)):
            with self.subTest(args=args):
                result = self.run_script(args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("without sudo", result.stderr)

    def test_root_piped_download_needs_a_commit_or_release_tag(self):
        self.command("id", "printf '0\\n'")
        curl_log = self.base / "curl.args"
        self.command("curl", 'printf "%s\\n" "$@" > "$CURL_LOG"; exit 1')
        env = {"CURL_LOG": str(curl_log)}
        result = self.run_script(("--systemd-backend", "1000"), env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("full commit hash or a release tag", result.stderr)
        self.assertFalse(curl_log.exists())
        ref = "a" * 40
        result = self.run_script(("--systemd-backend", "1000"), {**env, "REF": ref})
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(any(row.endswith(f"/archive/{ref}.tar.gz")
                            for row in curl_log.read_text().splitlines()))

    def test_piped_selinux_removal_downloads_nothing(self):
        # Removing the module uses nothing from the source, so it needs no
        # pinned ref and fetches no archive.
        self.command("id", "printf '0\\n'")
        curl_log = self.base / "curl.args"
        self.command("curl", 'printf "%s\\n" "$@" > "$CURL_LOG"; exit 1')
        self.command("semodule", "exit 0")
        result = self.run_script(("--uninstall-selinux",), {"CURL_LOG": str(curl_log)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("full commit hash", result.stderr)
        self.assertIn("is not loaded", result.stdout)
        self.assertFalse(curl_log.exists())

    def test_root_checkout_install_does_not_need_a_pinned_ref(self):
        checkout = self.base / "checkout"
        checkout.mkdir()
        shutil.copy2(ROOT / "install.sh", checkout / "install.sh")
        (checkout / "src").mkdir()
        (checkout / "src/sandbox-game").write_text("")
        self.command("id", "printf '0\\n'")
        log = self.base / "python.args"
        self.command("python3", 'printf "%s\\n" "$@" > "$PY_LOG"; exit 1')
        result = subprocess.run(["bash", str(checkout / "install.sh"),
                                 "--systemd-backend", "1000"], text=True,
                                env={**self.env, "PY_LOG": str(log)},
                                cwd=self.base, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("full commit hash or a release tag", result.stderr)
        self.assertIn("install-systemd.py", log.read_text())

    def test_restrict_audio_warns_about_old_pipewire_and_installs(self):
        if os.geteuid() == 0:
            self.skipTest("the per-user install refuses root")
        self.command("pw-cli", 'printf "\\t* core.version = \\"1.6.5\\"\\n"')
        self.command("pactl", "exit 1")
        self.command("pipewire", "exit 1")
        log = self.base / "install.args"
        self.command("install", 'printf "%s\\n" "$@" > "$INSTALL_LOG"; exit 1')
        result = subprocess.run(["bash", str(ROOT / "install.sh"), "--restrict-audio"],
                                text=True, env={**self.env, "INSTALL_LOG": str(log)},
                                cwd=self.base, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("1.6.5", result.stderr)
        self.assertIn("older than 1.6.6", result.stderr)
        self.assertIn("CVE-2026-5674", result.stderr)
        self.assertIn("game can bypass", result.stderr)
        self.assertTrue(log.read_text(), "installation did not start after the warning")

    def pipewire_version(self, pw_cli, pactl, pipewire):
        for name, body in zip(("pw-cli", "pactl", "pipewire"), (pw_cli, pactl, pipewire)):
            self.command(name, body)
        # As a strict caller runs it: a pipe closed early or a tool failing
        # would end that caller.
        script = ("set -eo pipefail; shopt -s inherit_errexit\n"
                  + (repo_path("sandbox-game-lib")).read_text()
                  + '\nversion="$(pipewire_version)"; printf "%s\\n" "$version"\n')
        result = subprocess.run(["bash", "-s"], input=script, text=True, env=self.env,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_pipewire_version_comes_from_the_running_daemon(self):
        self.assertEqual(self.pipewire_version(
            'printf "\\t* core.version = \\"1.6.9\\"\\n"',
            'printf "Server Name: PulseAudio (on PipeWire 1.6.8)\\n"',
            'printf "Linked with libpipewire 1.6.7\\n"'), "1.6.9")
        self.assertEqual(self.pipewire_version(
            "exit 1", 'printf "Server Name: PulseAudio (on PipeWire 1.6.8)\\n"',
            "exit 1"), "1.6.8")
        self.assertEqual(self.pipewire_version(
            "exit 1", "exit 1", 'printf "Linked with libpipewire 1.6.7\\n"'), "1.6.7")
        self.assertEqual(self.pipewire_version("exit 1", "exit 1", "exit 1"), "")

    def test_pipewire_version_survives_long_output_and_reads_the_linked_library(self):
        # The match comes first and much more follows: nothing may close the
        # pipe on the tool. pipewire --version names the library it was
        # built against before the one it runs with.
        self.assertEqual(self.pipewire_version(
            'printf "\\t* core.version = \\"1.6.9\\"\\n"; seq 200000', "exit 1", "exit 1"),
            "1.6.9")
        self.assertEqual(self.pipewire_version(
            "exit 1", "exit 1",
            'printf "pipewire\\nCompiled with libpipewire 1.6.5\\n'
            'Linked with libpipewire 1.6.11\\n"'), "1.6.11")

    def test_pipewire_version_comparison_is_numeric(self):
        script = (repo_path("sandbox-game-lib")).read_text() + (
            '\nfor v in 1.6.5 1.6.6 1.6.10 1.7 2.0; do\n'
            '    pipewire_at_least "$v" 1.6.6 && printf "%s yes\\n" "$v" '
            '|| printf "%s no\\n" "$v"\ndone\n')
        result = subprocess.run(["bash", "-s"], input=script, text=True, env=self.env,
                                capture_output=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["1.6.5 no", "1.6.6 yes", "1.6.10 yes", "1.7 yes", "2.0 yes"])


    def test_uninstall_selinux_checks_every_ps_label_without_sigpipe(self):
        self.command("id", "printf '0\\n'")
        semodule_log = self.base / "semodule.args"
        self.command("semodule",
                     'printf "%s\\n" "$*" >> "$SEMODULE_LOG"\n'
                     'if [ "$1" = -l ]; then printf "sandbox_pasta 1.0\\n"; fi')
        self.command("ps",
                     'printf ":sandbox_pasta_t:\\n"\n'
                     'i=0\n'
                     'while [ "$i" -lt 20000 ]; do\n'
                     '  printf "system_u:system_r:init_t:s0\\n"\n'
                     '  i=$((i + 1))\n'
                     'done')
        result = self.run_script(("--uninstall-selinux",),
                                 {"SEMODULE_LOG": str(semodule_log)})
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("still runs in sandbox_pasta_t", result.stderr)
        self.assertNotIn("-r", semodule_log.read_text().split())

    def test_uninstall_removes_dangling_symlinks_and_rejects_extra_arguments(self):
        binfile = self.home / ".local" / "bin" / "sandbox-game"
        binfile.parent.mkdir(parents=True)
        binfile.symlink_to(self.home / "missing-bin")
        helper = self.home / ".local" / "lib" / "sandbox-game" / "sandbox-seccomp"
        helper.parent.mkdir(parents=True)
        helper.symlink_to(self.home / "missing-helper")
        result = self.run_script(("--uninstall",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.lexists(binfile))
        self.assertFalse(os.path.lexists(helper))
        binfile.write_text("")
        result = self.run_script(("--uninstall", "--restrict-audio"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("usage:", result.stderr)
        self.assertTrue(binfile.is_file(), "uninstall ran before rejecting the argument")

    def test_uninstall_removes_partial_audio_and_restarts_wireplumber(self):
        conf = self.home / ".config"
        data = self.home / ".local" / "share"
        for path in (conf / "pipewire" / "sandbox-pulse.conf",
                     conf / "wireplumber" / "wireplumber.conf.d" /
                     "60-sandbox-audio.conf",
                     data / "wireplumber" / "scripts" / "sandbox-game" /
                     "sandbox-access.lua",
                     conf / "sandbox-game" / "audio-restart-pending"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
        systemctl_log = self.base / "systemctl.args"
        self.command("systemctl", 'printf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"')
        result = self.run_script(("--uninstall",),
                                 {"SYSTEMCTL_LOG": str(systemctl_log)})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((conf / "pipewire" / "sandbox-pulse.conf").exists())
        self.assertFalse((conf / "wireplumber" / "wireplumber.conf.d" /
                          "60-sandbox-audio.conf").exists())
        self.assertFalse((data / "wireplumber" / "scripts" / "sandbox-game" /
                          "sandbox-access.lua").exists())
        self.assertFalse((conf / "sandbox-game" / "audio-restart-pending").exists())
        calls = systemctl_log.read_text().splitlines()
        self.assertIn("--user restart wireplumber", calls)
        self.assertIn("--user daemon-reload", calls)

    def test_restrict_audio_retry_restarts_wireplumber_after_a_failure(self):
        for tool in ("pw-cli", "pactl", "pipewire"):
            self.command(tool, "exit 1")
        systemctl_log = self.base / "systemctl.args"
        restarted = self.base / "wireplumber-failed-once"
        self.command("systemctl",
                     'printf "%s\\n" "$*" >> "$SYSTEMCTL_LOG"\n'
                     'case "$*" in\n'
                     '  "--user restart wireplumber")\n'
                     '    [ -e "$RESTARTED" ] || { : > "$RESTARTED"; exit 1; } ;;\n'
                     'esac')
        env = {"SYSTEMCTL_LOG": str(systemctl_log), "RESTARTED": str(restarted)}
        first = subprocess.run(["bash", str(ROOT / "install.sh"), "--restrict-audio"],
                               text=True, env={**self.env, **env}, cwd=self.base,
                               capture_output=True, timeout=30)
        self.assertNotEqual(first.returncode, 0, first.stderr)
        marker = self.home / ".config" / "sandbox-game" / "audio-restart-pending"
        self.assertTrue(marker.is_file())
        second = subprocess.run(["bash", str(ROOT / "install.sh"), "--restrict-audio"],
                                text=True, env={**self.env, **env}, cwd=self.base,
                                capture_output=True, timeout=30)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertFalse(marker.exists())
        calls = systemctl_log.read_text().splitlines()
        self.assertEqual(calls.count("--user restart wireplumber"), 2)
        self.assertEqual(calls.count("--user restart sandbox-pulse.service"), 1)

    def test_gamescope_taskbar_helper_build_failure_leaves_launcher_usable(self):
        helper = self.home / ".local/lib/sandbox-game/gamescope-app-id.so"
        helper.parent.mkdir(parents=True)
        helper.write_text("stale")
        self.command("cc", "exit 1")
        result = subprocess.run(["bash", str(ROOT / "install.sh")], env=self.env, cwd=self.base,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("optional gamescope taskbar helper", result.stderr)
        self.assertFalse(helper.exists())
        self.assertTrue((self.home / ".local/bin/sandbox-game").is_file())

    @unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
    def test_gamescope_taskbar_helper_substitutes_only_the_fixed_id(self):
        helper = self.home / ".local/lib/sandbox-game/gamescope-app-id.so"
        def install(*args):
            subprocess.run(["bash", str(ROOT / "install.sh"), *args], env=self.env,
                           cwd=self.base, capture_output=True, check=True, timeout=30)
        install()
        self.assertTrue(helper.is_file())
        # A libdecor stand-in records what the installed helper forwards.
        lib = self.base / "decor.so"
        subprocess.run(["cc", "-shared", "-fPIC", "-o", str(lib), "-xc", "-"], check=True,
                       input=b'#include <stdio.h>\nvoid libdecor_frame_set_app_id(void *frame, const char *id)'
                             b'{ puts(id); }\n')
        result = subprocess.run([sys.executable, "-I", "-c", """
import ctypes, os
assert 'LD_PRELOAD' not in os.environ and 'SANDBOX_GAMESCOPE_APP_ID' not in os.environ
set_id = ctypes.CDLL(None).libdecor_frame_set_app_id
set_id.restype = None
for value in (b'gamescope', b'other', b'gamescope'):
    set_id(None, value)
"""], env={**self.env, "LD_PRELOAD": f"{helper}:{lib}", "SANDBOX_GAMESCOPE_APP_ID": "sandbox-game-Test"},
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["sandbox-game-Test", "other", "sandbox-game-Test"])
        install("--uninstall")
        self.assertFalse(helper.exists())

    def test_install_and_uninstall_display_helpers(self):
        if os.geteuid() == 0:
            self.skipTest("the per-user install refuses root")
        installed = self.home / ".local/lib/sandbox-game/virtual-gpu/xwayland-no-glamor"
        dri3 = installed.with_name("xwayland-dri3-filter")
        relay = self.home / ".local/lib/sandbox-game/sandbox-display"
        res = subprocess.run(["bash", str(ROOT / "install.sh")],
                             text=True, env=self.env, cwd=self.base,
                             capture_output=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(installed.is_file())
        self.assertEqual(installed.stat().st_mode & 0o777, 0o755)
        self.assertEqual(dri3.stat().st_mode & 0o777, 0o755)
        self.assertEqual(relay.read_bytes(), (ROOT / "src/sandbox-display").read_bytes())
        un = subprocess.run(["bash", str(ROOT / "install.sh"), "--uninstall"],
                            text=True, env=self.env, cwd=self.base,
                            capture_output=True, timeout=30)
        self.assertEqual(un.returncode, 0, un.stderr)
        self.assertFalse(installed.exists())
        self.assertFalse(installed.parent.exists())
        self.assertFalse(relay.exists())

    def test_piped_install_supports_pre_restructure_flat_archive(self):
        if os.geteuid() == 0:
            self.skipTest("the per-user install refuses root")
        import tarfile
        archive = self.base / "legacy.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, src in (
                ("sandbox-game", repo_path("sandbox-game")),
                ("sandbox-attach", repo_path("sandbox-attach")),
                ("sandbox-manager", repo_path("sandbox-manager")),
                ("sandbox-get-runtime", repo_path("sandbox-get-runtime")),
                ("sandbox-seccomp", repo_path("sandbox-seccomp")),
                ("sandbox-landlock", repo_path("sandbox-landlock")),
                ("sandbox-uid", repo_path("sandbox-uid")),
                ("sandbox-game-lib", repo_path("sandbox-game-lib")),
                ("sandbox-game-dialog", repo_path("sandbox-game-dialog")),
                ("sandbox-manager-lib.py", repo_path("sandbox-manager-lib.py")),
                ("sandbox-game-icon", repo_path("sandbox-game-icon")),
                ("sandbox-discord-bridge", repo_path("sandbox-discord-bridge")),
                ("nwjs-casefold.js", repo_path("nwjs-casefold.js")),
                ("nwjs-save-slots.js", repo_path("nwjs-save-slots.js")),
                ("nwjs-text-hook.js", repo_path("nwjs-text-hook.js")),
                ("sandbox-evb-unpack", repo_path("sandbox-evb-unpack")),
                ("sandbox-kirikiri-prep", repo_path("sandbox-kirikiri-prep")),
                ("sandbox-godot-pack", repo_path("sandbox-godot-pack")),
                ("renpy-release-key.asc", repo_path("renpy-release-key.asc")),
                ("kirikiri-release-mldsa87.pub", repo_path("kirikiri-release-mldsa87.pub")),
                ("kirikiri-release-ed448.pub", repo_path("kirikiri-release-ed448.pub")),
                ("virtual-gpu/xwayland-no-glamor", ROOT / "virtual-gpu/xwayland-no-glamor"),
                ("microvm/sandbox-vm-supervisor", ROOT / "microvm/sandbox-vm-supervisor"),
                ("microvm/sandbox-vm-initramfs", ROOT / "microvm/sandbox-vm-initramfs"),
                ("microvm/sandbox-vm-guest-agent", ROOT / "microvm/sandbox-vm-guest-agent"),
                ("microvm/build-sommelier.sh", ROOT / "microvm/build-sommelier.sh"),
                ("Sandbox game", repo_path("Sandbox game")),
                ("Sandbox game preferences", repo_path("Sandbox game preferences")),
                ("Stop sandboxed game", repo_path("Stop sandboxed game")),
                ("eu.nosini.SandboxManager.desktop", repo_path("eu.nosini.SandboxManager.desktop")),
                ("completions/sandbox-game", ROOT / "completions/sandbox-game"),
                ("completions/sandbox-attach", ROOT / "completions/sandbox-attach"),
            ):
                tar.add(src, arcname=f"run-in-sandbox-old/{name}")
        self.command("curl", f'cat "{archive}"')
        result = self.run_script((), {"REF": "0" * 40})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.home / ".local/bin/sandbox-game").is_file())
        self.assertTrue((self.home / ".local/bin/sandbox-manager").is_file())
        self.assertTrue((self.home / ".local/lib/sandbox-game/sandbox-seccomp").is_file())
        self.assertTrue((self.home / ".local/lib/sandbox-game/sandbox-game-lib").is_file())
        self.assertTrue((self.home / ".local/lib/sandbox-game/nwjs-casefold.js").is_file())
        self.assertTrue((self.home / ".local/share/nautilus/scripts/Sandbox game").is_file())
        self.assertTrue((self.home / ".local/share/applications/eu.nosini.SandboxManager.desktop").is_file())


class SatelliteScriptTests(unittest.TestCase):
    def test_cargo_target_dir_is_private_under_work(self):
        if os.geteuid() == 0:
            self.skipTest("the checkout build refuses root")
        temporary = tempfile.TemporaryDirectory(prefix="sandbox-satellite-test-")
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        checkout = base / "checkout"
        (checkout / "scripts").mkdir(parents=True)
        shutil.copy2(repo_path("get-satellite.sh"), checkout / "scripts/get-satellite.sh")
        (checkout / "scripts/get-satellite.sh").chmod(0o755)
        bindir = base / "bin"
        bindir.mkdir()
        commit = "e22d5d28c4f22b2f5edd5f2071a4a5ef85df7d57"
        def tool(name, body):
            path = bindir / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        tool("git", f'case "$*" in *"rev-parse FETCH_HEAD"*|*"rev-parse HEAD"*) printf "{commit}\\n" ;; esac')
        tool("pkg-config", "exit 0")
        tool("clang", "exit 0")
        target_log = base / "cargo.target"
        tool("cargo",
             'printf "%s\\n" "$CARGO_TARGET_DIR" > "$CARGO_LOG"\n'
             'work=${CARGO_TARGET_DIR%/target}\n'
             'mkdir -p "$CARGO_TARGET_DIR/release"\n'
             'printf "#!/bin/sh\\n" > "$CARGO_TARGET_DIR/release/xwayland-satellite"\n'
             'chmod 755 "$CARGO_TARGET_DIR/release/xwayland-satellite"\n'
             'printf license > "$work/LICENSE"')
        shared = base / "shared"
        shared.mkdir()
        home = base / "home"
        home.mkdir()
        result = subprocess.run(
            [str(checkout / "scripts/get-satellite.sh"), "--from-source"], text=True,
            env={**os.environ, "HOME": str(home), "PATH": str(bindir) + ":/usr/bin:/bin",
                 "SATELLITE_BUILD_DIR": str(shared), "CARGO_LOG": str(target_log)},
            cwd=base, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        target = Path(target_log.read_text().strip())
        self.assertTrue(target.is_relative_to(shared))
        self.assertEqual(target.parent.name[:5], "work.")
        self.assertNotEqual(target, shared / "target")
        self.assertFalse((shared / "target").exists())
        helpers = home / ".local/lib/sandbox-game"
        self.assertTrue((helpers / "sandbox-xwayland-satellite").is_file())
        self.assertTrue((helpers / "satellite-LICENSE").is_file())
        self.assertFalse((checkout / "sandbox-xwayland-satellite").exists())
        self.assertFalse((checkout / "satellite-LICENSE").exists())


if __name__ == "__main__":
    if not shutil.which("bwrap"):
        raise SystemExit("Run on the host: bwrap is required")
    unittest.main()
