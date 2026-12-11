#!/usr/bin/env python3
"""sandbox-kirikiri-prep: reading XP3 archives, unpacking XORed repacks and
what it changes in the game's overlay; built from archives made byte by byte.

Run on the host: python3 -m unittest tests.test_kirikiri_prep -v
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import resource
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREP = ROOT / "sandbox-kirikiri-prep"

loader = importlib.machinery.SourceFileLoader("sandbox_kirikiri_prep", str(PREP))
spec = importlib.util.spec_from_loader(loader.name, loader)
prep = importlib.util.module_from_spec(spec)
loader.exec_module(prep)

STARTUP = "Storages.addAutoPath(System.exePath + \"data.xp3>\");\r\n" \
          "KAGLoadScript(\"Initialize.tjs\");\r\n".encode("ascii")
PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
MPG = b"\x00\x00\x01\xba" + bytes(range(200))
TTF = b"\x00\x01\x00\x00" + bytes(range(255, 0, -1))


def chunk(tag, body):
    return tag + struct.pack("<Q", len(body)) + body


def xp3(files, xor=False, compress=False, hole=0, key_base=0x10203041):
    """An XP3 archive holding FILES (name -> bytes). With XOR every file is
    stored XORed with its adler value's low byte, as the repacks do; COMPRESS
    deflates each file. HOLE bytes of nothing (sparse) go before the index."""
    body = bytearray(prep.MAGIC + struct.pack("<Q", 0) + struct.pack("<I", 0))
    index = bytearray()
    for i, (name, data) in enumerate(files.items()):
        adler = key_base + i * 0x11
        key = adler & 0xFF
        stored = bytes(b ^ key for b in data) if xor else data
        packed = zlib.compress(stored) if compress else stored
        offset = len(body)
        body += packed
        raw_name = name.encode("utf-16-le")
        info = struct.pack("<IQQH", 0, len(data), len(packed), len(name)) + raw_name
        segm = struct.pack("<IQQQ", 1 if compress else 0, offset, len(data), len(packed))
        entry = chunk(b"info", info) + chunk(b"segm", segm) + chunk(b"adlr", struct.pack("<I", adler))
        index += chunk(b"File", entry)
    return bytes(body), bytes(index), hole


def write_xp3(path, files, **options):
    body, index, hole = xp3(files, **options)
    packed = zlib.compress(index)
    with open(path, "wb") as f:
        f.write(body)
        offset = len(body) + hole
        f.seek(offset)
        f.write(b"\x01" + struct.pack("<QQ", len(packed), len(index)) + packed)
        f.seek(len(prep.MAGIC))
        f.write(struct.pack("<Q", offset))
    return path


def run_prep(*args, limit=None):
    def cap():
        if limit:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    return subprocess.run([sys.executable, "-I", str(PREP), *map(str, args)],
                          capture_output=True, text=True, timeout=60, preexec_fn=cap)


class KiriKiriPrepTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kirikiri-prep-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.game = self.base / "game"
        self.game.mkdir()
        # No real fonts: a run must not depend on the machine's.
        self.fonts = self.base / "fonts"
        self.fonts.mkdir()
        original = prep.find_font
        prep.find_font = lambda roots=(str(self.fonts),): original(roots)
        self.addCleanup(setattr, prep, "find_font", original)

    def prepare(self, source=None):
        with contextlib.redirect_stdout(io.StringIO()):
            return prep.prepare(str(self.game), str(source) if source else None)

    def test_plain_archive_is_read_in_place(self):
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP, "bg.png": PNG}, compress=True)
        result = run_prep("--check", self.game)
        self.assertEqual((result.returncode, result.stdout), (0, "plain\n"), result.stderr)
        self.assertEqual(self.prepare(), 0)
        self.assertTrue((self.game / "data.xp3").exists())
        self.assertFalse((self.game / "data").exists())
        self.assertEqual(json.loads((self.game / prep.STAMP).read_text())["kind"], "plain")

    def test_xored_repack_decodes_every_kind_of_file(self):
        files = {"startup.tjs": STARTUP, "image/bg.png": PNG, "movie/op.mpg": MPG,
                 "font/game.ttf": TTF, "system/Config.tjs": "// 設定\r\n".encode("cp932")}
        write_xp3(self.game / "data.xp3", files, xor=True)
        result = run_prep("--check", self.game)
        self.assertEqual((result.returncode, result.stdout), (0, "xored\n"), result.stderr)
        self.assertEqual(self.prepare(), 0)
        for name, data in files.items():
            with self.subTest(name=name):
                self.assertEqual((self.game / "data" / name).read_bytes(), data)
        self.assertFalse((self.game / "data.xp3").exists())

    def test_plainly_stored_file_in_a_xored_archive_stays_as_it_is(self):
        body, index, _ = xp3({"startup.tjs": STARTUP, "bg.png": PNG}, xor=True)
        # bg.png stored plain despite its key, as some repacks leave images.
        start = body.index(bytes(b ^ ((0x10203041 + 0x11) & 0xFF) for b in PNG))
        body = body[:start] + PNG + body[start + len(PNG):]
        archive = self.game / "data.xp3"
        packed = zlib.compress(index)
        archive.write_bytes(body + b"\x01" + struct.pack("<QQ", len(packed), len(index)) + packed)
        with open(archive, "r+b") as f:
            f.seek(len(prep.MAGIC))
            f.write(struct.pack("<Q", len(body)))
        self.prepare()
        self.assertEqual((self.game / "data" / "bg.png").read_bytes(), PNG)
        self.assertEqual((self.game / "data" / "startup.tjs").read_bytes(), STARTUP)

    def test_archive_in_another_cipher_is_left_to_proton(self):
        noise = bytes((i * 167 + 13) % 256 for i in range(4000))
        write_xp3(self.game / "data.xp3", {"startup.tjs": noise, "bg.png": noise})
        result = run_prep("--check", self.game)
        self.assertEqual(result.returncode, prep.UNREADABLE, result.stdout)
        self.assertIn("encrypted", result.stderr)
        # The prep refuses it too, rather than running the engine on it.
        result = run_prep(self.game)
        self.assertEqual(result.returncode, prep.UNREADABLE)
        self.assertFalse((self.game / prep.STAMP).exists())

    def test_folder_without_kirikiri_files_says_so(self):
        (self.game / "sub").mkdir()
        write_xp3(self.game / "sub" / "data.xp3", {"startup.tjs": STARTUP})
        result = run_prep(self.game)
        self.assertEqual(result.returncode, prep.NOT_KIRIKIRI)
        self.assertIn("no startup.tjs or .xp3 archive at the top", result.stderr)

    def test_index_is_read_without_loading_the_archive(self):
        # 3 GiB of hole before the index: reading the whole file would need
        # far more memory than the cap allows.
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP}, hole=3 << 30)
        result = run_prep("--check", self.game, limit=512 << 20)
        self.assertEqual((result.returncode, result.stdout), (0, "plain\n"), result.stderr)

    def test_after_init_marker_is_replaced_but_a_real_script_is_not(self):
        system = self.game / "system"
        system.mkdir()
        (self.game / "startup.tjs").write_bytes(STARTUP)
        cases = {
            "shift-jis": "// 初期化後の処理\r\nfoo();\r\n".encode("cp932"),
            "utf-8": "// 初期化\r\nfoo();\r\n".encode("utf-8"),
            "utf-16": "// 初期化後の処理です\r\n".encode("utf-16-le"),
        }
        for label, script in cases.items():
            with self.subTest(script=label):
                (system / "AfterInit.tjs").write_bytes(script)
                (self.game / prep.STAMP).unlink(missing_ok=True)
                self.prepare()
                self.assertEqual((system / "AfterInit.tjs").read_bytes(), script)
        (system / "AfterInit.tjs").write_bytes(b"\x01\x00")
        (self.game / prep.STAMP).unlink()
        self.prepare()
        self.assertEqual((system / "AfterInit.tjs").read_bytes(), b"\xff\xfe/\x00/\x00\r\x00\n\x00")

    def test_updated_archives_are_prepared_again(self):
        install = self.base / "install"
        install.mkdir()
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP, "scenario/a.ks": b"old\r\n"}, xor=True)
        # The overlay's view: the install's files, and what earlier runs did.
        shutil.copy2(install / "data.xp3", self.game / "data.xp3")
        self.prepare(install)
        self.assertEqual((self.game / "data/scenario/a.ks").read_bytes(), b"old\r\n")
        self.assertFalse((self.game / "data.xp3").exists())
        # Unchanged: nothing is done again.
        (self.game / "data/scenario/a.ks").write_bytes(b"left alone")
        self.prepare(install)
        self.assertEqual((self.game / "data/scenario/a.ks").read_bytes(), b"left alone")
        # An update on the host, which the overlay's whiteout hides from /game.
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP, "scenario/a.ks": b"new\r\n"},
                  xor=True)
        os.utime(install / "data.xp3", ns=(1, 1))
        self.prepare(install)
        self.assertEqual((self.game / "data/scenario/a.ks").read_bytes(), b"new\r\n")

    def test_native_and_proton_runs_share_one_save_folder(self):
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP}, xor=True)
        # Saves both ways of running made before they were shared.
        proton = self.game / "savedata"
        proton.mkdir()
        (proton / "data0.bmp").write_bytes(b"proton 0")
        (proton / "datasu.ksd").write_bytes(b"proton system")
        os.utime(proton / "datasu.ksd", ns=(1, 1))
        native = self.game / "data" / "savedata"
        native.mkdir(parents=True)
        (native / "data1.bmp").write_bytes(b"native 1")
        (native / "datasu.ksd").write_bytes(b"native system")
        (native / "data0.bmp").write_bytes(b"native 0")
        os.utime(native / "data0.bmp", ns=(1, 1))
        self.prepare()
        self.assertTrue(native.is_symlink())
        self.assertEqual(os.readlink(native), os.path.join("..", "savedata"))
        self.assertEqual(sorted(p.name for p in proton.iterdir()),
                         ["data0.bmp", "data0.bmp.native", "data1.bmp", "datasu.ksd",
                          "datasu.ksd.proton"])
        # The newer of each pair in place, the other kept beside it.
        self.assertEqual((proton / "data0.bmp").read_bytes(), b"proton 0")
        self.assertEqual((proton / "data0.bmp.native").read_bytes(), b"native 0")
        self.assertEqual((proton / "datasu.ksd").read_bytes(), b"native system")
        self.assertEqual((proton / "datasu.ksd.proton").read_bytes(), b"proton system")
        # Written through the link, a native save is where Proton looks.
        (native / "data2.bmp").write_bytes(b"native 2")
        self.assertEqual((proton / "data2.bmp").read_bytes(), b"native 2")
        # Later runs, with the stamp current, leave the link alone.
        self.prepare()
        self.assertTrue(native.is_symlink())

    def test_saves_are_shared_on_a_run_whose_stamp_is_current(self):
        # A capture prepared before saves were shared: the stamp matches, so
        # nothing is unpacked again, but the saves are still brought together.
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP}, xor=True)
        self.prepare()
        os.unlink(self.game / "data" / "savedata")
        (self.game / "data" / "savedata").mkdir()
        (self.game / "data" / "savedata" / "data0.bmp").write_bytes(b"native")
        self.prepare()
        self.assertTrue((self.game / "data" / "savedata").is_symlink())
        self.assertEqual((self.game / "savedata" / "data0.bmp").read_bytes(), b"native")

    def test_plain_archives_keep_their_saves_where_they_are(self):
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP})
        self.prepare()
        self.assertFalse((self.game / "savedata").exists())
        self.assertFalse((self.game / "data").exists())

    def test_install_option_reaches_the_command_line(self):
        install = self.base / "install"
        install.mkdir()
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP}, xor=True)
        result = run_prep("--install", install, self.game)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.game / "data" / "startup.tjs").read_bytes(), STARTUP)

    def test_font_has_msgothic_metrics_where_there_is_one(self):
        # Noto Sans CJK's taller lines cut subtitles off at the bottom of a
        # dialogue box sized for MS Gothic: a font made to its metrics wins.
        for folder, name in (("a-symbols", "OpenSymbol.ttf"), ("b-serif", "C059-BdIta.otf"),
                             ("noto", "NotoSansCJKjp-VF.otf"), ("noto2", "NotoSansCJK-Regular.ttc"),
                             ("vl", "VL-Gothic-Regular.ttf"), ("vl2", "VL-PGothic-Regular.ttf")):
            (self.fonts / folder).mkdir()
            (self.fonts / folder / name).write_bytes(b"font")
        expected = ("vl2/VL-PGothic-Regular.ttf", "vl/VL-Gothic-Regular.ttf",
                    "noto/NotoSansCJKjp-VF.otf", "noto2/NotoSansCJK-Regular.ttc",
                    "a-symbols/OpenSymbol.ttf")
        for found in expected:
            with self.subTest(found=found):
                self.assertEqual(prep.find_font(), str(self.fonts / found))
                (self.fonts / found).unlink()


if __name__ == "__main__":
    unittest.main()
