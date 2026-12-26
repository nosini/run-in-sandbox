"""PE icon parsing and isolated local icon extraction."""
import errno
import importlib.machinery
import importlib.util
import os
import resource
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path


def module(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    result = importlib.util.module_from_spec(spec)
    loader.exec_module(result)
    return result


icons = module("game_icons", repo_path("sandbox-game-icon"))
manager = module("icon_manager", repo_path("sandbox-manager-lib.py"))
def png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


PNG = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
       + png_chunk(b"IDAT", zlib.compress(b"\0\xff\0\0\xff")) + png_chunk(b"IEND", b""))


def png_header(width, height, rest=b""):
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + rest)


def ico(*images):
    """An .ico file holding these (width, data) images."""
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, payload = b"", b""
    for width, data in images:
        entries += struct.pack("<BBBBHHII", width % 256, width % 256, 0, 0, 1, 32, len(data), offset + len(payload))
        payload += data
    return header + entries + payload


try:
    import gi
    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf  # noqa: F401
    HAVE_PIXBUF = True
except (ImportError, ValueError):
    HAVE_PIXBUF = False


def executable():
    data = bytearray(0x600)
    data[:2] = b"MZ"
    struct.pack_into("<I", data, 0x3C, 0x80)
    data[0x80:0x84] = b"PE\0\0"
    struct.pack_into("<H", data, 0x86, 1)
    struct.pack_into("<H", data, 0x94, 224)
    struct.pack_into("<H", data, 0x98, 0x10B)
    struct.pack_into("<II", data, 0x98 + 96 + 16, 0x1000, 0x400)
    struct.pack_into("<IIII", data, 0x98 + 224 + 8, 0x400, 0x1000, 0x400, 0x200)
    def directory(offset, entries):
        struct.pack_into("<HH", data, 0x200 + offset + 12, 0, len(entries))
        for index, entry in enumerate(entries):
            struct.pack_into("<II", data, 0x200 + offset + 16 + index * 8, *entry)
    directory(0, [(3, 0x80000020), (14, 0x80000040)])
    directory(0x20, [(7, 0x80000060)])
    directory(0x40, [(1, 0x80000080)])
    directory(0x60, [(1033, 0xA0)])
    directory(0x80, [(1033, 0xB0)])
    group = struct.pack("<HHHBBBBHHIH", 0, 1, 1, 1, 1, 0, 0, 1, 32, len(PNG), 7)
    struct.pack_into("<IIII", data, 0x2A0, 0x10E0, len(PNG), 0, 0)
    struct.pack_into("<IIII", data, 0x2B0, 0x10C0, len(group), 0, 0)
    data[0x2C0:0x2C0 + len(group)] = group
    data[0x2E0:0x2E0 + len(PNG)] = PNG
    return data


class IconTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def extract(self, data):
        path = self.base / "input"
        path.write_bytes(data)
        with path.open("rb") as stream:
            kind, images = icons.extract(stream)
            return kind, list(images)

    def test_pe_group_icons_reference_image_resource_ids(self):
        kind, (data,) = self.extract(executable())
        self.assertEqual(kind, "ico")
        self.assertEqual(struct.unpack_from("<HHH", data), (0, 1, 1))
        self.assertEqual(data[22:], PNG)

    def test_truncated_and_out_of_bounds_resources_are_refused(self):
        for data in (b"MZ", b"not an icon", executable()[:0x250]):
            with self.subTest(size=len(data)), self.assertRaises((ValueError, struct.error)):
                self.extract(data)
        data = executable()
        struct.pack_into("<I", data, 0x2A0, 0xFFFFFFF0)
        self.assertEqual(self.extract(data), ("ico", []))

    def test_ico_images_are_offered_largest_first(self):
        kind, images = self.extract(ico((16, PNG), (0, png_header(256, 256)), (32, PNG)))
        self.assertEqual(kind, "ico")
        self.assertEqual([icons.dimensions(kind, data) for data in images], [(256, 256), (1, 1), (1, 1)])

    def test_header_bytes_are_counted_once_against_the_read_limit(self):
        for data in (png_header(1, 1), ico((1, PNG))):
            with self.subTest(size=len(data)):
                with patch.object(icons, "MAX_BYTES", len(data)):
                    kind, images = self.extract(data)
                self.assertTrue(images)
        with patch.object(icons, "MAX_BYTES", len(png_header(1, 1)) - 1):
            with self.assertRaises(ValueError):
                self.extract(png_header(1, 1))

    def helper(self, data):
        path = self.base / "input"
        path.write_bytes(data)
        with path.open("rb") as stream:
            return subprocess.run([sys.executable, "-I", str(repo_path("sandbox-game-icon")), "-"], stdin=stream,
                                  capture_output=True, timeout=20)

    @unittest.skipUnless(HAVE_PIXBUF, "needs GdkPixbuf")
    def test_an_undecodable_large_frame_falls_back_to_a_smaller_one(self):
        broken = png_header(64, 64, png_chunk(b"IDAT", b"not zlib") + png_chunk(b"IEND", b""))
        result = self.helper(ico((64, broken), (1, PNG)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(b"\x89PNG\r\n\x1a\n"))

    @unittest.skipUnless(HAVE_PIXBUF, "needs GdkPixbuf")
    def test_valid_large_image_has_room_for_decoder_threads_and_buffers(self):
        width = 4096
        pixels = (b"\0" + b"\xff\0\0\xff" * width) * width
        data = png_header(width, width, png_chunk(b"IDAT", zlib.compress(pixels))
                          + png_chunk(b"IEND", b""))
        result = self.helper(data)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(b"\x89PNG\r\n\x1a\n"))

    @unittest.skipUnless(HAVE_PIXBUF, "needs GdkPixbuf")
    def test_decoder_errors_are_retryable_when_no_frame_succeeds(self):
        data = png_header(64, 64, png_chunk(b"IDAT", b"not zlib") + png_chunk(b"IEND", b""))
        result = self.helper(ico((64, data)))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(b"Image decoder failed", result.stderr)
        self.assertEqual(result.stdout, b"")

    @unittest.skipUnless(HAVE_PIXBUF, "needs GdkPixbuf")
    def test_oversized_and_missing_icons_are_refused_before_decoding(self):
        for data in (png_header(20000, 20000, png_chunk(b"IEND", b"")), b"not an icon",
                     ico((0, png_header(5000, 5000)))):
            with self.subTest(data=data[:24]):
                result = self.helper(data)
                self.assertEqual(result.returncode, icons.NO_ICON, result.stderr)
                self.assertEqual(result.stdout, b"")

    @unittest.skipUnless(os.environ.get("TEST_ICON_SANDBOX"), "needs bwrap and GdkPixbuf")
    def test_embedded_icon_is_decoded_in_isolation_and_cached_as_png(self):
        library = manager.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"),
                                  home=self.base, config=self.base / "config")
        entry = library.create("Icon test")
        path = Path(entry["directory"]) / "play.exe"
        path.write_bytes(executable())
        icon = library.icon(entry)
        self.assertIsNotNone(icon)
        self.assertTrue(icon.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        stamp = icon.stat().st_mtime_ns
        self.assertEqual(library.icon(entry), icon)
        self.assertEqual(icon.stat().st_mtime_ns, stamp)

    def test_malformed_group_icon_is_skipped_instead_of_failing_the_file(self):
        data = executable()
        struct.pack_into("<I", data, 0x2B4, 2)  # RT_GROUP_ICON payload shorter than its header
        self.assertEqual(self.extract(data), ("ico", []))

    def test_size_prepared_clamps_even_when_the_decoder_reports_more_than_max(self):
        class Loader:
            def __init__(self):
                self.sizes = []
                self.prepared = None

            def connect(self, signal, callback):
                self.prepared = callback

            def write(self, data):
                self.prepared(self, icons.MAX_SIZE + 1, icons.MAX_SIZE + 1)

            def close(self):
                pass

            def set_size(self, width, height):
                self.sizes.append((width, height))

            def get_pixbuf(self):
                return None

        class PixbufLoader:
            loader = Loader()

            @classmethod
            def new_with_type(cls, kind):
                return cls.loader

        class GdkPixbuf:
            pass

        GdkPixbuf.PixbufLoader = PixbufLoader
        loader = PixbufLoader.loader
        with self.assertRaises(ValueError):
            icons.decode(GdkPixbuf, "png", PNG)
        self.assertEqual(loader.sizes, [(128, 128)])


class ManagerIconTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def icon_library(self):
        helpers = self.base / "helpers"
        helpers.mkdir()
        (helpers / "sandbox-game-icon").write_text("")
        library = manager.Library(repo_path("sandbox-game"), helpers, repo_path("Sandbox game"),
                                  home=self.base, config=self.base / "config")
        entry = library.create("game")
        for name in ("a.exe", "b.exe"):
            (Path(entry["directory"]) / name).write_bytes(b"MZ")
        return library, entry

    @staticmethod
    def finished(code, output=b""):
        return subprocess.CompletedProcess([], code, output, b"")

    def test_extractor_tmpfs_is_sized_before_it_is_mounted(self):
        library, entry = self.icon_library()
        with patch.object(library, "_run_icon", return_value=self.finished(manager.Library.NO_ICON)) as run:
            self.assertIsNone(library.icon(entry))
        words = run.call_args.args[0]
        index = words.index("--tmpfs")
        self.assertEqual(words[index - 2:index + 2],
                         ["--size", str(manager.ICON_TMPFS_BYTES), "--tmpfs", "/tmp"])

    def test_the_reader_runs_under_a_filter_its_nested_sandbox_works_under(self):
        # Glycin decodes in a bwrap of its own, so this decodes for real, and
        # looks at what the same filter refuses.
        bwrap = ["bwrap", "--unshare-all", "--unshare-user", "--ro-bind", "/", "/", "--proc", "/proc",
                 "--dev", "/dev"]
        if not shutil.which("bwrap") or subprocess.run([*bwrap, "true"], capture_output=True).returncode:
            self.skipTest("bwrap cannot start here")
        library = manager.Library(repo_path("sandbox-game"), repo_path("sandbox-game").parent,
                                  repo_path("Sandbox game"), home=self.base, config=self.base / "config")
        probe = ("import ctypes, os, socket\n"
                 "libc = ctypes.CDLL(None, use_errno=True)\n"
                 "def call(*args):\n"
                 "    ctypes.set_errno(0); libc.syscall(*args); return ctypes.get_errno()\n"
                 "print(open('/proc/self/status').read().split('Seccomp:')[1].split()[0], flush=True)\n"
                 "print(call(250, 0, 0, 0), call(101, 0, 0, 0, 0), call(41, 2, 1, 0), call(425, 1, 0),\n"
                 "      call(323, 1), call(308, -1, 0), call(161, 0), call(41, 16, 3, 15), call(41, 16, 3, 0), flush=True)\n"
                 "import resource\n"
                 "resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
                 "print(*resource.getrlimit(resource.RLIMIT_CORE), flush=True)\n"
                 f"os.execvp('bwrap', {[*bwrap, 'echo', 'nested']!r})\n")
        result = library._run_icon([*bwrap, sys.executable, "-I", "-c", probe], subprocess.DEVNULL,
                                   seccomp=library.icon_filter)
        lines = result.stdout.decode().split("\n")
        self.assertEqual(lines[0], "2", result.stderr)
        if os.uname().machine == "x86_64":
            # keyctl, ptrace, an IP socket, io_uring; userfaultfd for user mode alone,
            # setns, chroot, device events; and the routing socket bwrap needs.
            self.assertEqual(lines[1].split(), [str(n) for n in (
                errno.EPERM, errno.EPERM, errno.EAFNOSUPPORT, errno.ENOSYS,
                errno.EPERM, errno.EPERM, errno.EPERM, errno.EPROTONOSUPPORT, 0)])
        # What crashes in there does not start the host's crash handler.
        if resource.getrlimit(resource.RLIMIT_CORE)[1] != 0:
            self.assertEqual(lines[2], "1 1")
        self.assertEqual(lines[3], "nested", result.stderr)
        if subprocess.run([sys.executable, "-I", "-c", "import gi; gi.require_version('GdkPixbuf', '2.0');"
                           "from gi.repository import GdkPixbuf"], capture_output=True).returncode:
            self.skipTest("no GdkPixbuf to decode with")
        bitmap = struct.pack("<IiiHHIIiiII", 40, 16, 32, 1, 32, 0, 1024, 0, 0, 0, 0) + b"\x20\x60\xa0\xff" * 256 + bytes(64)
        ico = struct.pack("<HHHBBBBHHII", 0, 1, 1, 16, 16, 0, 0, 1, 32, len(bitmap), 22) + bitmap
        for name, data in (("icon.png", PNG), ("icon.ico", ico)):
            with self.subTest(name=name):
                entry = library.create("game " + name)
                (Path(entry["directory"]) / name).write_bytes(data)
                self.assertIsNotNone(library.icon(entry))
                self.assertTrue(library.valid_icon_png(library.icon(entry).read_bytes()))

    def test_the_readers_core_limit_holds_without_prlimit_and_for_debugged_games(self):
        if resource.getrlimit(resource.RLIMIT_CORE)[1] == 0:
            self.skipTest("the core limit is 0 here already, and cannot be raised")
        library = manager.Library(repo_path("sandbox-game"), repo_path("sandbox-game").parent,
                                  repo_path("Sandbox game"), home=self.base, config=self.base / "config")
        probe = ("import resource\n"
                 "resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
                 "print(*resource.getrlimit(resource.RLIMIT_CORE), end='')\n")
        # Stands in for bwrap, and puts the probe under the filter as that does.
        fake = self.base / "bwrap"
        fake.write_text(f'''#!{sys.executable} -I
import ctypes, os, sys
program = os.fdopen(int(sys.argv[2]), "rb").read()
class Prog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_char_p)]
libc = ctypes.CDLL(None, use_errno=True)
libc.prctl(38, 1, 0, 0, 0)
if libc.prctl(22, 2, ctypes.byref(Prog(len(program) // 8, program)), 0, 0):
    sys.exit(os.strerror(ctypes.get_errno()))
os.execv(sys.argv[3], sys.argv[3:])
''')
        fake.chmod(0o755)
        which = shutil.which
        for env, have in (({}, True), ({}, False), ({"SANDBOX_CORE_DUMPS": "1"}, True)):
            library._icon_filter = None
            with self.subTest(env=env, prlimit=have), patch.dict(os.environ, env), \
                    patch.object(manager.shutil, "which",
                                 side_effect=lambda name: which(name) if have or name != "prlimit" else None):
                result = library._run_icon([str(fake), sys.executable, "-I", "-c", probe],
                                           subprocess.DEVNULL, seccomp=library.icon_filter)
                self.assertEqual(result.stdout.decode(), "1 1", result.stderr)

    def test_a_filter_that_takes_too_long_is_tried_once_and_blocks_nothing(self):
        library, entry = self.icon_library()
        free = []

        def run(args, **kwargs):
            # From another thread: the lock is one its holder can take again.
            other = threading.Thread(target=lambda: free.append(library.lock.acquire(timeout=0.1)))
            other.start()
            other.join()
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        with patch.object(manager.subprocess, "run", side_effect=run):
            self.assertIsNone(library.icon(entry))
        self.assertEqual(free, [True])
        self.assertFalse((library.capture(entry["name"]) / "icon.json").exists())

    def test_oversized_stdout_is_killed_and_bounded(self):
        script = "import sys; sys.stdout.buffer.write(b'x' * (2 * 1024 * 1024))"
        result = manager.Library._run_icon([sys.executable, "-I", "-c", script], subprocess.DEVNULL)
        self.assertNotEqual(result.returncode, 0)
        self.assertGreater(len(result.stdout), 0)
        self.assertLessEqual(len(result.stdout), manager.MAX_ICON_PNG_BYTES + 64 * 1024)

    def test_non_png_stdout_is_never_written_or_negative_cached(self):
        library, entry = self.icon_library()
        capture = library.capture(entry["name"])
        with patch.object(library, "_run_icon", return_value=self.finished(0, b"not a png")) as run:
            self.assertIsNone(library.icon(entry))
            self.assertEqual(run.call_count, 2)
        self.assertFalse((capture / "icon.json").exists())
        self.assertFalse((capture / "icons").exists())

    def test_valid_png_stdout_is_cached(self):
        library, entry = self.icon_library()
        with patch.object(library, "_run_icon", return_value=self.finished(0, PNG)) as run:
            icon = library.icon(entry)
            self.assertEqual(icon.read_bytes(), PNG)
            run.assert_called_once()
        with patch.object(library, "_run_icon") as run:
            self.assertEqual(library.icon(entry), icon)
            run.assert_not_called()

    def test_a_retryable_failure_does_not_stop_a_later_candidate(self):
        library, entry = self.icon_library()
        with patch.object(library, "_run_icon",
                          side_effect=[self.finished(1), self.finished(0, PNG)]) as run:
            icon = library.icon(entry)
        self.assertEqual(icon.read_bytes(), PNG)
        self.assertEqual(run.call_count, 2)


if __name__ == "__main__":
    unittest.main()
