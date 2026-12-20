#!/usr/bin/env python3
"""sandbox-evb-unpack, the detection of Enigma Virtual Box packages and of
NW.js apps in a zip in sandbox-game-lib, and how "Sandbox game" launches such
a game.

Run on the host: python3 -m unittest tests.test_evb_unpack -v
"""
import importlib.machinery
import importlib.util
import json
import os
import random
import resource
import shlex
import signal
import struct
import subprocess
import tempfile
import time
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
UNPACK = repo_path("sandbox-evb-unpack")

loader = importlib.machinery.SourceFileLoader("sandbox_evb_unpack", str(UNPACK))
spec = importlib.util.spec_from_loader(loader.name, loader)
evb = importlib.util.module_from_spec(spec)
loader.exec_module(evb)


# ---- an aPLib encoder, enough to reach every kind of token ------------------

class Bits:
    def __init__(self):
        self.out = bytearray()
        self.tag = 0
        self.left = 0

    def bit(self, value):
        if not self.left:
            self.tag = len(self.out)
            self.out.append(0)
            self.left = 8
        self.left -= 1
        if value:
            self.out[self.tag] |= 1 << self.left

    def gamma(self, value):
        assert value >= 2
        digits = bin(value)[3:]
        for index, digit in enumerate(digits):
            self.bit(digit == "1")
            self.bit(index < len(digits) - 1)


def aplib_pack(data):
    """Greedy aPLib: literals, 4-bit single bytes, short, long and repeated matches."""
    bits = Bits()
    if not data:
        return bytes(bits.out)
    bits.out.append(data[0])
    position, last, after_match = 1, 0, False
    chains = {}

    def remember(at):
        if at + 3 <= len(data):
            chains.setdefault(bytes(data[at:at + 3]), []).append(at)

    def length_at(offset):
        length = 0
        while position + length < len(data) and data[position + length] == data[position + length - offset]:
            length += 1
        return length

    remember(0)
    while position < len(data):
        best, best_offset = 0, 0
        for start in reversed(chains.get(bytes(data[position:position + 3]), [])[-64:]):
            length = length_at(position - start)
            if length > best:
                best, best_offset = length, position - start
        repeat = length_at(last) if last and not after_match else 0
        step = 1
        if repeat >= 2 and repeat >= best:
            bits.bit(1), bits.bit(0)
            bits.gamma(2)
            bits.gamma(repeat)
            step, after_match = repeat, True
        elif best >= 2 and best_offset < 128 and best <= 3:
            bits.bit(1), bits.bit(1), bits.bit(0)
            bits.out.append(best_offset << 1 | (best - 2))
            last, step, after_match = best_offset, best, True
        elif best >= 4 or (best >= 2 and 128 <= best_offset < 1280) or (best >= 3 and best_offset < 32000):
            extra = (best_offset >= 32000) + (best_offset >= 1280) + 2 * (best_offset < 128)
            if best - extra >= 2:
                bits.bit(1), bits.bit(0)
                bits.gamma((best_offset >> 8) + (2 if after_match else 3))
                bits.out.append(best_offset & 0xFF)
                bits.gamma(best - extra)
                last, step, after_match = best_offset, best, True
            else:
                best = 0
        if step == 1 and not (repeat >= 2 and repeat >= best) and not (best >= 2 and step > 1):
            near = next((offset for offset in range(1, 16)
                         if offset <= position and data[position - offset] == data[position]), 0)
            if data[position] == 0 or near:
                bits.bit(1), bits.bit(1), bits.bit(1)
                for shift in (3, 2, 1, 0):
                    bits.bit((near >> shift) & 1)
            else:
                bits.bit(0)
                bits.out.append(data[position])
            after_match = False
        for at in range(position, position + step):
            remember(at)
        position += step
    bits.bit(1), bits.bit(1), bits.bit(0)
    bits.out.append(0)
    return bytes(bits.out)


class AplibTests(unittest.TestCase):
    def samples(self):
        rng = random.Random(7)
        words = [bytes(rng.choice(b"abcdefgh") for _ in range(rng.randint(2, 9))) for _ in range(40)]
        text = b" ".join(rng.choice(words) for _ in range(6000))
        far = bytes(rng.randrange(256) for _ in range(40000))
        yield b"x"
        yield b"\0" * 300
        yield bytes(range(256)) * 3
        yield text
        # Matches 1280 and 32000 bytes back or more take longer encodings.
        yield far[:2000] + far[:2000] + far + far[:500]
        yield bytes(rng.randrange(256) for _ in range(5000))

    def test_round_trip(self):
        for sample in self.samples():
            with self.subTest(size=len(sample)):
                packed = aplib_pack(sample)
                self.assertEqual(bytes(evb.aplib_depack(packed, len(sample))), sample)

    def test_more_than_recorded_is_refused(self):
        packed = aplib_pack(b"\0" * 1000)
        with self.assertRaises(evb.Corrupt):
            evb.aplib_depack(packed, 999)

    def test_truncated_and_backward_data_is_refused(self):
        packed = aplib_pack(b"hello hello hello hello")
        with self.assertRaises(evb.Corrupt):
            evb.aplib_depack(packed[:-3], 100)
        # A short match five bytes back, with one byte written.
        with self.assertRaises(evb.Corrupt):
            evb.aplib_depack(bytes([ord("a"), 0b11000000, 5 << 1]), 100)


# ---- Enigma Virtual Box packages, as EVB has written them since 2018 ---------

def folder(name, *children):
    return (name, list(children))


def stored(name, data, compress=False):
    return (name, bytes(data), compress)


def evb_exe(entries, magic=b"EVB\x00", sections=b".enigma1"):
    """A PE-like file with a .enigma1 section name and an EVB file table."""
    table, blobs = bytearray(), bytearray()

    def node(name, kind, count, extra):
        table.extend(struct.pack("<I8sI", 0, b"", count))
        table.extend(name.encode("utf-16-le") + b"\0\0" + bytes([kind]) + extra)

    def walk(items):
        for item in items:
            if isinstance(item[1], list):
                node(item[0], evb.FOLDER, len(item[1]), bytes(25))
                walk(item[1])
            else:
                name, data, compress = item
                blob = data
                if compress:
                    chunks = [aplib_pack(data[i:i + 4096]) for i in range(0, len(data), 4096)]
                    sizes = []
                    for index, chunk in enumerate(chunks):
                        sizes += [len(chunk)] if index == len(chunks) - 1 else [len(chunk), 4096, 0]
                    head = struct.pack("<II", 8 + 4 * len(sizes), 0) + struct.pack(f"<{len(sizes)}I", *sizes)
                    blob = head + b"".join(chunks)
                node(name, evb.FILE, 0, struct.pack(evb.TABLE_FILE, b"", len(data), b"", b"", b"", b"",
                                                    b"", len(blob)))
                blobs.extend(blob)

    walk(entries)
    # The root's node is read four bytes long and its last byte read again:
    # it overlaps the first entry's size, left zero here.
    main = struct.pack("<I8s", len(table) + 11, b"") + struct.pack("<I", len(entries))[:3]
    header = b"MZ" + bytes(126) + b"PE\0\0" + bytes(100) + sections + bytes(200)
    return header + magic + bytes(60) + main + bytes(table) + bytes(blobs)


def nw_zip(files, method=zipfile.ZIP_DEFLATED):
    """A zip of FILES ({name: bytes}, a name ending in a separator a folder),
    as NW.js reads package.nw."""
    out = BytesIO()
    with zipfile.ZipFile(out, "w", method) as archive:
        for name, data in files.items():
            archive.writestr(zipfile.ZipInfo(name) if name.endswith(("/", "\\")) else name, data)
    return out.getvalue()


def lying_zip(records, last=b"package.json", prefix=b""):
    """A zip directory of RECORDS bare records and one named LAST, whose end
    record states it holds one: zipfile reads as many as the size has room for."""
    def record(name):
        return b"PK\x01\x02" + bytes(24) + struct.pack("<HHH", len(name), 0, 0) + bytes(12) + name
    directory = record(b"a") * records + record(last)
    end = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, len(directory), len(prefix), 0)
    return prefix + directory + end


def nw_exe(files):
    """The Windows NW.js with its app appended as a zip, as TyranoBuilder and
    Construct export a game."""
    return b"MZ" + bytes(126) + b"PE\0\0" + bytes(4000) + nw_zip(files)


class UnpackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="evb-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.dest = self.base / "game"
        self.dest.mkdir()

    def pack(self, *entries, **options):
        exe = self.base / "Game.exe"
        exe.write_bytes(evb_exe(list(entries), **options))
        return exe

    def unpack(self, exe, *extra):
        return subprocess.run(["python3", "-I", str(UNPACK), *extra, str(exe), str(self.dest)],
                              capture_output=True, text=True, timeout=60)

    def test_unpacks_the_default_folder_and_skips_the_rest(self):
        text = b"plugin data " * 3000
        exe = self.pack(
            folder("%DEFAULT FOLDER%",
                   stored("package.json", b'{"name": "", "main": "www/index.html"}'),
                   stored("nw.dll", b"windows runtime"),
                   stored("Game.exe", b"not this one"),
                   folder("locales", stored("en-US.pak", b"x")),
                   folder("www",
                          stored("index.html", b"<html></html>"),
                          folder("js", stored("plugins.js", text, compress=True),
                                 stored("empty.js", b"")),
                          # Runtime names count only at the top.
                          folder("locales", stored("readme.dll", b"kept")))),
            folder("%Application Data%", stored("elsewhere.txt", b"no")))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("%Application Data%", result.stderr)
        found = sorted(str(p.relative_to(self.dest)) for p in self.dest.rglob("*"))
        self.assertEqual(found, [".evb-unpacked", "package.json", "www", "www/index.html", "www/js",
                                 "www/js/empty.js", "www/js/plugins.js", "www/locales",
                                 "www/locales/readme.dll"])
        self.assertEqual((self.dest / "www/js/plugins.js").read_bytes(), text)
        self.assertEqual((self.dest / "www/js/empty.js").read_bytes(), b"")

    def test_an_unchanged_exe_is_not_unpacked_again(self):
        exe = self.pack(folder("%DEFAULT FOLDER%", stored("index.html", b"one")))
        self.assertEqual(self.unpack(exe).returncode, 0)
        marker = json.loads((self.dest / ".evb-unpacked").read_text())
        self.assertEqual(marker["exe"], "Game.exe")
        (self.dest / "index.html").write_text("the game's own change")
        again = self.unpack(exe)
        self.assertEqual((again.returncode, again.stderr), (0, ""))
        self.assertEqual((self.dest / "index.html").read_text(), "the game's own change")
        # A new version of the game is unpacked over the old.
        exe.write_bytes(evb_exe([folder("%DEFAULT FOLDER%", stored("index.html", b"two!"))]))
        self.assertEqual(self.unpack(exe).returncode, 0)
        self.assertEqual((self.dest / "index.html").read_bytes(), b"two!")

    def test_a_link_in_place_of_a_folder_or_file_is_not_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.dest / "www").symlink_to(outside)
        exe = self.pack(folder("%DEFAULT FOLDER%", folder("www", stored("index.html", b"x"))))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse((self.dest / ".evb-unpacked").exists())

        (self.dest / "www").unlink()
        (self.dest / "index.html").symlink_to(outside / "target")
        exe = self.pack(folder("%DEFAULT FOLDER%", stored("index.html", b"x")))
        self.assertEqual(self.unpack(exe).returncode, 0)
        self.assertFalse((self.dest / "index.html").is_symlink())
        self.assertFalse((outside / "target").exists())

    def test_a_fifo_marker_does_not_block_unpacking(self):
        os.mkfifo(self.dest / evb.MARKER)
        exe = self.pack(folder("%DEFAULT FOLDER%", stored("index.html", b"x")))
        result = subprocess.run(["python3", "-I", str(UNPACK), str(exe), str(self.dest)],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dest / "index.html").read_bytes(), b"x")
        self.assertFalse((self.dest / evb.MARKER).is_symlink())
        self.assertEqual(json.loads((self.dest / evb.MARKER).read_text())["exe"], "Game.exe")

    def test_a_top_level_marker_folder_is_refused_without_leaving_a_temporary_file(self):
        exe = self.pack(folder("%DEFAULT FOLDER%",
                               folder(evb.MARKER, stored("inside.txt", b"x")),
                               stored("index.html", b"x")))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.dest / evb.MARKER).exists())
        self.assertEqual(list(self.dest.glob(".evb-*.tmp")), [])

    def test_a_failed_marker_write_removes_the_temporary_file(self):
        (self.dest / evb.MARKER).mkdir()
        exe = self.pack(folder("%DEFAULT FOLDER%", stored("index.html", b"x")))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(list(self.dest.glob(".evb-*.tmp")), [])

    def test_listing_a_fifo_fails_without_hanging(self):
        pipe = self.base / "Game.exe"
        os.mkfifo(pipe)
        result = subprocess.run(["python3", "-I", str(UNPACK), "--list", str(pipe)],
                                capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("sandbox-evb-unpack:", result.stderr)

    def test_a_symlink_as_the_exe_is_refused(self):
        exe = self.pack(folder("%DEFAULT FOLDER%", stored("index.html", b"x")))
        link = self.base / "Link.exe"
        link.symlink_to(exe)
        result = self.unpack(link)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_names_that_leave_the_folder_are_refused(self):
        for name in ("..", ".", "a/b", "a\\b", "C:x", ""):
            with self.subTest(name=name):
                exe = self.pack(folder("%DEFAULT FOLDER%", stored(name, b"x")))
                result = self.unpack(exe)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(sorted(os.listdir(self.dest)), [])
                self.assertEqual(sorted(os.listdir(self.base)), ["Game.exe", "game"])

    def test_damaged_tables_and_data_are_refused(self):
        good = evb_exe([folder("%DEFAULT FOLDER%", stored("index.html", b"x" * 100))])
        exe = self.base / "Game.exe"
        for label, data in (("data cut off", good[:-10]),
                            ("table cut off", good[:len(good) - 160])):
            with self.subTest(label):
                exe.write_bytes(data)
                result = self.unpack(exe)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse((self.dest / ".evb-unpacked").exists())

    def test_not_an_evb_package(self):
        exe = self.base / "Game.exe"
        exe.write_bytes(b"MZ" + bytes(1000))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, evb.NOT_EVB)
        self.assertIn("neither an Enigma Virtual Box package nor an NW.js app", result.stderr)
        # A zip, but not an NW.js app: no package.json at its top.
        exe.write_bytes(nw_exe({"www/package.json": b"{}", "index.html": b""}))
        self.assertEqual(self.unpack(exe).returncode, evb.NOT_EVB)
        self.assertEqual(os.listdir(self.dest), [])

    def test_unpacks_a_zip_on_the_end_of_the_exe(self):
        exe = self.base / "Game.exe"
        exe.write_bytes(nw_exe({"package.json": b'{"name": "tyrano"}', "index.html": b"<p>",
                                "data\\scenario\\first.ks": b"*start",
                                "nw.dll": b"runtime", "tyrano/libs.js": b"x" * 5000}))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, 0, result.stderr)
        found = sorted(str(path.relative_to(self.dest)) for path in self.dest.rglob("*"))
        self.assertEqual(found, [".evb-unpacked", "data", "data/scenario", "data/scenario/first.ks",
                                 "index.html", "package.json", "tyrano", "tyrano/libs.js"])
        self.assertEqual((self.dest / "tyrano/libs.js").read_bytes(), b"x" * 5000)
        self.assertEqual(json.loads((self.dest / ".evb-unpacked").read_text())["exe"], "Game.exe")
        # Unchanged, it is not unpacked again.
        (self.dest / "index.html").write_text("edited")
        self.assertEqual(self.unpack(exe).returncode, 0)
        self.assertEqual((self.dest / "index.html").read_text(), "edited")

    def test_unpacks_package_nw(self):
        package = self.base / "package.nw"
        package.write_bytes(nw_zip({"package.json": b"{}", "www/index.html": b""}))
        result = self.unpack(package)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dest / "www/index.html").is_file())
        listed = subprocess.run(["python3", "-I", str(UNPACK), "--list", str(package)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(listed.stdout.splitlines(), ["package.json", "www/", "www/index.html"])

    def test_zip_names_that_leave_the_folder_are_refused(self):
        exe = self.base / "Game.exe"
        for name in ("../up.txt", "a/../../up.txt", "C:x", ".evb-unpacked", "/up.txt", "\\up.txt",
                     "Game.exe", "GAME.EXE/x"):
            with self.subTest(name=name):
                exe.write_bytes(nw_exe({"package.json": b"{}", name: b"x"}))
                result = self.unpack(exe)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(os.listdir(self.dest), [])
                self.assertEqual(sorted(os.listdir(self.base)), ["Game.exe", "game"])

    def test_a_package_nw_in_package_nw_is_refused(self):
        # It would replace the zip in /game, which the next launch would then
        # find changed and no zip.
        package = self.base / "package.nw"
        for name in ("package.nw", "Package.NW/index.html"):
            with self.subTest(name=name):
                content = nw_zip({"package.json": b"{}", name: b"x"})
                package.write_bytes(content)
                result = self.unpack(package)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("refusing the file name", result.stderr)
                self.assertEqual(os.listdir(self.dest), [])
                self.assertEqual(package.read_bytes(), content)

    def test_folders_written_with_windows_separators_unpack(self):
        package = self.base / "package.nw"
        package.write_bytes(nw_zip({"package.json": b"{}", "data\\": b"", "data\\scenario\\": b"",
                                    "data\\scenario\\first.ks": b"*start"}))
        result = self.unpack(package)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.dest / "data/scenario/first.ks").read_bytes(), b"*start")

    def test_an_apps_own_locales_folder_is_unpacked_from_a_zip(self):
        # Beside an EVB package's .exe, locales/ is the Windows NW.js's; in a
        # zip, which holds only the app, it is the game's.
        package = self.base / "package.nw"
        package.write_bytes(nw_zip({"package.json": b"{}", "locales/en.json": b"{}"}))
        result = self.unpack(package)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dest / "locales/en.json").is_file())

    def test_damaged_or_unreadable_zips_fail_without_a_traceback(self):
        package = self.base / "package.nw"
        # Deflated data that does not inflate: its first block of a type
        # that does not exist.
        content = bytearray(nw_zip({"package.json": b"{}", "big.txt": b"text " * 1000}))
        at = content.index(b"big.txt") + len(b"big.txt")
        content[at] = 0xff
        # A zip version zipfile does not know.
        newer = bytearray(nw_zip({"package.json": b"{}"}))
        newer[newer.index(b"PK\x01\x02") + 6] = 64
        # LZMA, whose header may ask for any amount of memory.
        lzma = nw_zip({"package.json": b"{}"}, zipfile.ZIP_LZMA)
        for what, data, code in (("deflate", content, 1), ("version", newer, evb.NOT_EVB), ("lzma", lzma, 1)):
            with self.subTest(what=what):
                package.write_bytes(bytes(data))
                result = self.unpack(package)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse((self.dest / ".evb-unpacked").exists())

    def test_a_zip_whose_data_lies_is_refused(self):
        data = bytearray(nw_exe({"package.json": b"{}", "big.bin": b"\0" * 100000}))
        # The CRC no longer matches what the entry holds.
        at = data.index(b"PK\x01\x02") + 16
        data[at:at + 4] = b"\xff\xff\xff\xff"
        exe = self.base / "Game.exe"
        exe.write_bytes(bytes(data))
        result = self.unpack(exe)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.dest / ".evb-unpacked").exists())

    def test_a_zip_directory_with_more_records_than_it_states_is_refused(self):
        # Counted before zipfile makes an object of each, in a process that
        # could not hold them all.
        exe = self.base / "Game.exe"
        exe.write_bytes(lying_zip(evb.MAX_ZIP_ENTRIES, prefix=b"MZ" + bytes(1000)))

        def cap():
            resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))

        result = subprocess.run(["python3", "-I", str(UNPACK), "--list", str(exe)], capture_output=True,
                                text=True, timeout=60, preexec_fn=cap)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("zip directory larger than any game needs", result.stderr)
        # One fewer is a size a game may have.
        exe.write_bytes(lying_zip(evb.MAX_ZIP_ENTRIES - 1, prefix=b"MZ" + bytes(1000)))
        with open(exe, "rb") as packed:
            data = packed.read()
            self.assertEqual(evb.zip_entries(data, zipfile._EndRecData(packed)), evb.MAX_ZIP_ENTRIES)

    def test_evb_bytes_in_a_zip_carrying_file_are_not_taken_for_a_table(self):
        # "EVB\0" in the Windows NW.js or in a game file, followed by data
        # that is no file table, or by nothing: the zip is what is unpacked.
        for after in (b"\x01" * 200, bytes(200)):
            with self.subTest(after=after[:1]):
                exe = self.base / "Game.exe"
                exe.write_bytes(b"MZ" + bytes(126) + b"PE\0\0" + bytes(100) + b"EVB\x00" + after
                                + nw_zip({"package.json": b"{}", "index.html": b"<p>"}))
                result = self.unpack(exe)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue((self.dest / "index.html").is_file())
                (self.dest / "index.html").unlink()
                (self.dest / ".evb-unpacked").unlink()
                package = self.base / "package.nw"
                # Stored, so that the bytes are in the file as they are.
                with zipfile.ZipFile(package, "w", zipfile.ZIP_STORED) as archive:
                    archive.writestr("data.bin", b"EVB\x00" + after)
                    archive.writestr("package.json", b"{}")
                result = self.unpack(package)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.dest / "data.bin").read_bytes(), b"EVB\x00" + after)
                for name in ("data.bin", "package.json", ".evb-unpacked"):
                    (self.dest / name).unlink()

    def test_list(self):
        exe = self.pack(folder("%DEFAULT FOLDER%", stored("package.json", b"{}"),
                               folder("www", stored("index.html", b""))))
        result = subprocess.run(["python3", "-I", str(UNPACK), "--list", str(exe)],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stdout.splitlines(), ["package.json", "www/", "www/index.html"])


class DetectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="evb-lib-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def lib(self, body, *args):
        script = f". {shlex.quote(str(repo_path('sandbox-game-lib')))}\n" + body
        return subprocess.run(["bash", "-c", script, "lib", *args], capture_output=True, text=True,
                              env={**os.environ, "HOME": str(self.base)}, timeout=60)

    def lib_capped(self, body, *args, limit=512 << 20, timeout=5):
        """Run BODY as the library does, in a process capped and killed whole."""
        script = f". {shlex.quote(str(repo_path('sandbox-game-lib')))}\n" + body

        def cap():
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

        process = subprocess.Popen(
            ["bash", "-c", script, "lib", *args], env={**os.environ, "HOME": str(self.base)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True, preexec_fn=cap)
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            self.fail(f"is_evb_nwapp did not stop within {timeout}s")
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def engine(self, selection):
        result = self.lib('set -o pipefail\nresolve_selection "$1"\ngame_engine "$1" auto\n'
                          'printf "%s\\n" "$R_ENGINE"\n', str(selection))
        self.assertEqual(result.stderr, "")
        return result.stdout.strip()

    def test_a_packed_nwjs_game_runs_on_nwjs(self):
        game = self.base / "Packed Game"
        game.mkdir()
        (game / "Game.exe").write_bytes(evb_exe([folder("%DEFAULT FOLDER%",
                                                        stored("Package.JSON", b"{}"))]))
        (game / "a-helper.exe").write_bytes(b"MZ" + bytes(100))
        self.assertEqual(self.lib('packed_nwapp "$1"', str(game)).stdout, "Game.exe\n")
        self.assertEqual(self.engine(game), "nwjs")
        self.assertEqual(self.engine(game / "Game.exe"), "nwjs")
        self.assertEqual(self.engine(game / "a-helper.exe"), "proton")

    def test_an_nwjs_app_in_a_zip_runs_on_nwjs(self):
        # TyranoBuilder and Construct: the app on the end of the Windows
        # NW.js's .exe, which only counts beside that runtime's own files.
        game = self.base / "Tyrano Game"
        game.mkdir()
        exe = game / "TyranoGame.exe"
        exe.write_bytes(nw_exe({"package.json": b"{}", "index.html": b""}))
        (game / "a-helper.exe").write_bytes(b"MZ" + bytes(100))
        self.assertEqual(self.engine(game), "proton")
        self.assertEqual(self.engine(exe), "proton")
        (game / "nw.pak").write_bytes(b"")
        self.assertEqual(self.lib('packed_nwapp "$1"', str(game)).stdout, "TyranoGame.exe\n")
        self.assertEqual(self.engine(game), "nwjs")
        self.assertEqual(self.engine(exe), "nwjs")
        self.assertEqual(self.engine(game / "a-helper.exe"), "proton")
        # Without package.json at the top of the zip, it is no NW.js app.
        exe.write_bytes(nw_exe({"app/package.json": b"{}"}))
        self.assertEqual(self.engine(game), "proton")
        # Never through a link.
        link = game / "Link.exe"
        exe.write_bytes(nw_exe({"package.json": b"{}"}))
        link.symlink_to(exe)
        self.assertEqual(self.lib('is_zip_nwapp "$1" || echo no', str(link)).stdout, "no\n")

    def test_package_nw_runs_on_nwjs(self):
        game = self.base / "Construct Game"
        game.mkdir()
        (game / "Game.exe").write_bytes(b"MZ" + bytes(100))
        package = game / "package.nw"
        package.write_bytes(nw_zip({"package.json": b"{}", "index.html": b""}))
        self.assertEqual(self.lib('packed_nwapp "$1"', str(game)).stdout, "package.nw\n")
        self.assertEqual(self.engine(game), "nwjs")
        self.assertEqual(self.engine(package), "nwjs")
        # In any case, as Windows finds it.
        package = package.rename(game / "Package.NW")
        self.assertEqual(self.lib('packed_nwapp "$1"', str(game)).stdout, "Package.NW\n")
        self.assertEqual(self.engine(game), "nwjs")
        package = package.rename(game / "package.nw")
        # A package.nw folder is an unpacked app, its game the folder above.
        package.unlink()
        package.mkdir()
        (package / "package.json").write_text("{}")
        result = self.lib('resolve_selection "$1"; printf "%s\n%s\n" "$R_APPDIR" "$R_GAMEDIR"',
                          str(game))
        self.assertEqual(result.stdout.splitlines(), [str(package), str(game)])
        self.assertEqual(self.engine(game), "nwjs")

    def test_other_packed_programs_and_linux_builds_are_not_taken_for_it(self):
        game = self.base / "Other"
        game.mkdir()
        exe = game / "Game.exe"
        exe.write_bytes(evb_exe([folder("%DEFAULT FOLDER%", stored("data.bin", b"x"))]))
        self.assertEqual(self.engine(game), "proton")
        # The section name alone, or the table alone, is not enough.
        exe.write_bytes(evb_exe([folder("%DEFAULT FOLDER%", stored("package.json", b"{}"))],
                                sections=b".text"))
        self.assertEqual(self.engine(game), "proton")
        exe.write_bytes(evb_exe([folder("%DEFAULT FOLDER%", stored("package.json", b"{}"))],
                                magic=b"EVX\x00"))
        self.assertEqual(self.engine(game), "proton")
        # A Linux build beside it still wins.
        exe.write_bytes(evb_exe([folder("%DEFAULT FOLDER%", stored("package.json", b"{}"))]))
        (game / "start.sh").write_text("#!/bin/sh\n")
        self.assertEqual(self.engine(game), "native")


    def test_zip_detection_does_not_read_a_directory_that_lies_about_its_size(self):
        # Records of 47 bytes, with package.json last: zipfile would read
        # them all, ten seconds here and a hundred and fifty times that at
        # the largest directory allowed. A game has far fewer files.
        game = self.base / "Lying"
        game.mkdir()
        package = game / "package.nw"
        package.write_bytes(lying_zip(2 * evb.MAX_ZIP_ENTRIES))
        started = time.monotonic()
        result = self.lib_capped('is_zip_nwapp "$1"; echo "rc=$?"', str(package), timeout=20)
        elapsed = time.monotonic() - started
        self.assertEqual(result.stdout, "rc=1\n", result.stderr)
        self.assertLess(elapsed, 2)
        # As many records as a game may have, package.json among them, all
        # the same; and appended to an .exe.
        package.write_bytes(lying_zip(evb.MAX_ZIP_ENTRIES - 1, prefix=b"MZ" + bytes(5000)))
        result = self.lib_capped('is_zip_nwapp "$1"; echo "rc=$?"', str(package), limit=256 << 20,
                                 timeout=10)
        self.assertEqual(result.stdout, "rc=0\n", result.stderr)
        package.write_bytes(lying_zip(10, last=b"www/package.json"))
        self.assertEqual(self.lib('is_zip_nwapp "$1"; echo "rc=$?"', str(package)).stdout, "rc=1\n")

    def test_detection_reads_in_bounded_steps(self):
        # A sparse .exe of gigabytes, with no line break in it, used to be held
        # whole in memory by grep; the check now reads it a chunk at a time.
        game = self.base / "Huge"
        game.mkdir()
        exe = game / "Game.exe"
        with open(exe, "wb") as out:
            out.write(b"MZ.enigma1\n")
            out.truncate(3 << 30)
        result = subprocess.run(
            ["bash", "-c", f". {shlex.quote(str(repo_path('sandbox-game-lib')))}\n"
             'ulimit -v 1048576; is_evb_nwapp "$1"; echo "rc=$?"', "lib", str(exe)],
            capture_output=True, text=True, timeout=120, env={**os.environ, "HOME": str(self.base)})
        self.assertEqual(result.stdout, "rc=1\n", result.stderr)
        self.assertNotIn("memory", result.stderr)
        # Found across a chunk's edge, far into the file, all the same.
        packed = evb_exe([folder("%DEFAULT FOLDER%", stored("package.json", b"{}"))])
        at = packed.index(b"EVB\x00")
        moved = packed[:at] + bytes((1 << 20) - 2 - at) + packed[at:]
        exe.write_bytes(moved)
        self.assertEqual(self.lib('is_evb_nwapp "$1" && echo yes', str(exe)).stdout, "yes\n")
        # Never through a link.
        link = game / "Link.exe"
        link.symlink_to(exe)
        self.assertEqual(self.lib('is_evb_nwapp "$1" || echo no', str(link)).stdout, "no\n")

    def test_detection_does_not_scan_a_giant_sparse_exe(self):
        # The section name is there from the start, but the file has no
        # section table and no EVB table: scanning its logical length would
        # take many seconds at 100% CPU.
        game = self.base / "Sparse"
        game.mkdir()
        exe = game / "Game.exe"
        with open(exe, "wb") as out:
            out.write(b"MZ.enigma1\n")
            out.truncate(16 << 30)
        started = time.monotonic()
        result = self.lib_capped('is_evb_nwapp "$1"; echo "rc=$?"', str(exe), timeout=4)
        elapsed = time.monotonic() - started
        self.assertEqual(result.stdout, "rc=1\n", result.stderr)
        self.assertNotIn("memory", result.stderr.lower())
        self.assertLess(elapsed, 0.5)


class LauncherTests(unittest.TestCase):
    """What "Sandbox game" hands sandbox-game for a packed game."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="evb-launch-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        helpers = self.home / ".local/lib/sandbox-game"
        helpers.mkdir(parents=True)
        for name in ("sandbox-game-lib", "sandbox-evb-unpack"):
            (helpers / name).symlink_to(repo_path(name))
        self.game = self.home / "Packed"
        self.game.mkdir()
        (self.game / "Game.exe").write_bytes(evb_exe([folder("%DEFAULT FOLDER%",
                                                             stored("package.json", b"{}"))]))
        self.nwjs = self.home / "nwjs"
        self.nwjs.mkdir()
        (self.nwjs / "nw").write_text("#!/bin/sh\n")
        (self.nwjs / "nw").chmod(0o755)
        self.record = self.home / "record"
        self.backend = self.home / "backend"
        self.backend.write_text(f"""#!/bin/bash
[ "$1" != --print-name ] || {{ echo packed; exit 0; }}
printf '%s\\0' "$@" > {shlex.quote(str(self.record))}
""")
        self.backend.chmod(0o755)

    def launch(self, selection):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin",
               "XDG_CONFIG_HOME": str(self.home / ".config"), "NWJS_DIR": str(self.nwjs),
               "SANDBOX_BACKEND": str(self.backend), "SANDBOX_DIALOG": "/bin/false",
               "NAUTILUS_SCRIPT_SELECTED_FILE_PATHS": f"{selection}\n"}
        result = subprocess.run([str(repo_path("Sandbox game"))], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.record.read_bytes().split(b"\0")[:-1]

    def test_the_unpacker_is_bound_in_and_named_to_the_nwjs_command(self):
        for selection in (self.game, self.game / "Game.exe"):
            with self.subTest(selection=selection.name):
                args = [arg.decode() for arg in self.launch(selection)]
                at = args.index("/sandbox-evb-unpack")
                self.assertEqual(args[at - 2:at],
                                 ["--ro", str(self.home / ".local/lib/sandbox-game/sandbox-evb-unpack")])
                self.assertNotIn("--proton", args)
                game = args.index(str(self.game))
                command = args[game + 1:]
                self.assertEqual(command[:2], ["sh", "-c"])
                # name, app (chosen in the sandbox), fix, nw, packed .exe,
                # plugin list fix, display
                self.assertEqual(command[3:5], ["_", "Packed"])
                self.assertEqual(command[5], "")
                self.assertEqual(command[8], "Game.exe")
                self.assertIn("$plugins", command[9])
                self.assertIn(command[10], ("wayland", "x11"))

    def test_a_zip_carrying_exe_or_package_nw_is_unpacked_the_same_way(self):
        (self.game / "Game.exe").write_bytes(nw_exe({"package.json": b"{}"}))
        (self.game / "nw.pak").write_bytes(b"")
        args = [arg.decode() for arg in self.launch(self.game)]
        self.assertIn("/sandbox-evb-unpack", args)
        self.assertEqual(args[args.index(str(self.game)) + 9], "Game.exe")
        (self.game / "Package.nw").write_bytes(nw_zip({"package.json": b"{}"}))
        args = [arg.decode() for arg in self.launch(self.game)]
        self.assertEqual(args[args.index(str(self.game)) + 9], "Package.nw")
        # Selected itself, as when the folder is.
        args = [arg.decode() for arg in self.launch(self.game / "Package.nw")]
        self.assertEqual(args[args.index(str(self.game)) + 9], "Package.nw")

    def test_launch_with_proton_runs_the_exe_itself(self):
        config = self.home / ".config/sandbox-game/games"
        config.mkdir(parents=True)
        (config / "packed").write_text("launch_with=proton\n")
        args = [arg.decode() for arg in self.launch(self.game)]
        self.assertNotIn("/sandbox-evb-unpack", args)
        self.assertEqual(args[-1], "/game/Game.exe")


if __name__ == "__main__":
    unittest.main()
