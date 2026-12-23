#!/usr/bin/env python3
"""sandbox-kirikiri-prep: reading XP3 archives, unpacking XORed repacks and
what it changes in the game's overlay; built from archives made byte by byte.

Run on the host: python3 -m unittest tests.test_kirikiri_prep -v
"""
import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import json
import os
import resource
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
PREP = repo_path("sandbox-kirikiri-prep")


def read_text(path):
    return Path(path).read_text(encoding="utf-8")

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


def xp3(files, xor=False, compress=False, hole=0, key_base=0x10203041, keys=None, pad=True):
    """An XP3 archive holding FILES (name -> bytes). With XOR every file is
    stored XORed with its adler value's low byte, as the repacks do; COMPRESS
    deflates each file. HOLE bytes of nothing (sparse) go before the index.
    KEYS gives some files' adler values; without PAD the first file's data
    starts right after the 19-byte header, as in an old archive."""
    body = bytearray(prep.MAGIC + struct.pack("<Q", 0) + (struct.pack("<I", 0) if pad else b""))
    index = bytearray()
    for i, (name, data) in enumerate(files.items()):
        adler = (keys or {}).get(name, key_base + i * 0x11)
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
    return write_index(path, body, index, hole)


def write_index(path, body, index, hole=0, cut=0):
    """BODY, then INDEX deflated (less its last CUT bytes)."""
    packed = zlib.compress(index)
    packed = packed[:len(packed) - cut]
    with open(path, "wb") as f:
        f.write(body)
        offset = len(body) + hole
        f.seek(offset)
        f.write(b"\x01" + struct.pack("<QQ", len(packed), len(index)) + packed)
        f.seek(len(prep.MAGIC))
        f.write(struct.pack("<Q", offset))
    return path


def run_prep(*args, limit=None, cwd=None):
    def cap():
        if limit:
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    return subprocess.run([sys.executable, "-I", str(PREP), *map(str, args)],
                          capture_output=True, text=True, timeout=60, preexec_fn=cap, cwd=cwd)


def file_entry(name, segm, adler=0x41):
    info = struct.pack("<IQQH", 0, 0, 0, len(name)) + name.encode("utf-16-le")
    return chunk(b"File", chunk(b"info", info) + chunk(b"segm", segm)
                 + chunk(b"adlr", struct.pack("<I", adler)))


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
        # The archive itself: krkrsdl3 finds no startup.tjs in its folder.
        self.assertEqual(self.prepare(), str(self.game / "data.xp3"))
        self.assertTrue((self.game / "data.xp3").exists())
        self.assertFalse((self.game / "data").exists())
        stamp = json.loads((self.game / prep.STAMP).read_text())
        self.assertEqual((stamp["kind"], stamp["data"]), ("plain", "data.xp3"))
        self.assertEqual(self.prepare(), str(self.game / "data.xp3"))
        # A stamp from when the folder was named instead is not believed.
        (self.game / prep.STAMP).write_text(json.dumps(dict(stamp, data=".")))
        self.assertEqual(self.prepare(), str(self.game / "data.xp3"))

    def test_the_archive_run_is_the_one_kirikiri_starts_from(self):
        write_xp3(self.game / "bgm.xp3", {"a.ogg": b"OggS"})
        write_xp3(self.game / "patch.xp3", {"startup.tjs": STARTUP})
        self.assertEqual(self.prepare(), str(self.game / "patch.xp3"))
        write_xp3(self.game / "main.xp3", {"startup.tjs": STARTUP})
        self.assertEqual(self.prepare(), str(self.game / "main.xp3"))
        write_xp3(self.game / "Data.XP3", {"startup.tjs": STARTUP})
        self.assertEqual(self.prepare(), str(self.game / "Data.XP3"))

    def test_cf_is_put_where_the_engine_looks(self):
        # The engine's System.exeName, with .cf for its extension.
        (self.game / "Game.cf").write_bytes(b"cf")
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP})
        # What a run on the folder left: a copy, maybe of an older Game.cf.
        (self.game / ".cf").write_bytes(b"stale")
        self.prepare()
        self.assertEqual((self.game / "data.cf").read_bytes(), b"cf")
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP}, xor=True)
        os.utime(self.game / "data.xp3", ns=(1, 1))
        self.prepare()
        self.assertEqual((self.game / "data" / ".cf").read_bytes(), b"cf")

    def test_xored_repack_decodes_every_kind_of_file(self):
        files = {"startup.tjs": STARTUP, "image/bg.png": PNG, "movie/op.mpg": MPG,
                 "font/game.ttf": TTF, "system/Config.tjs": "// 設定\r\n".encode("cp932")}
        write_xp3(self.game / "data.xp3", files, xor=True)
        result = run_prep("--check", self.game)
        self.assertEqual((result.returncode, result.stdout), (0, "xored\n"), result.stderr)
        self.assertEqual(self.prepare(), str(self.game / "data"))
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

    # ---- archives from anywhere: --check reads them on the host -----------

    def check(self, limit=512 << 20):
        return run_prep("--check", "--", self.game, limit=limit)

    def assert_refused(self, result):
        self.assertEqual(result.returncode, prep.UNREADABLE, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_an_index_that_inflates_beyond_its_bound_is_refused_in_little_memory(self):
        # 200 MB of segment records from a few hundred KB of zlib: each would
        # become a Python object, gigabytes of them.
        segm = struct.pack("<IQQQ", 0, 0, 0, 0) * (200_000_000 // 28)
        index = chunk(b"File", chunk(b"info", struct.pack("<IQQH", 0, 0, 0, 0)) + chunk(b"segm", segm))
        write_index(self.game / "data.xp3", prep.MAGIC + bytes(12), index)
        self.assert_refused(self.check(limit=256 << 20))

    def test_too_many_files_are_refused(self):
        entry = file_entry("a.txt", struct.pack("<IQQQ", 0, 0, 0, 0))
        index = entry * (prep.MAX_ENTRIES + 1)
        write_index(self.game / "data.xp3", prep.MAGIC + bytes(12), index)
        self.assert_refused(self.check())

    def test_offsets_and_sizes_out_of_range_are_refused_not_crashed_on(self):
        cases = {
            "index offset": lambda: (prep.MAGIC + struct.pack("<Q", 1 << 63) + bytes(4), b""),
            "chunk size": lambda: (prep.MAGIC + bytes(12), b"File" + struct.pack("<Q", 1 << 63)),
            "file offset": lambda: (prep.MAGIC + bytes(12), file_entry(
                "startup.tjs", struct.pack("<IQQQ", 0, 1 << 63, 4, 4))),
            "nul in name": lambda: (prep.MAGIC + bytes(12) + STARTUP, file_entry(
                "start\0up.tjs", struct.pack("<IQQQ", 0, 23, len(STARTUP), len(STARTUP)))),
        }
        for label, make in cases.items():
            with self.subTest(label):
                body, index = make()
                archive = self.game / "data.xp3"
                if label == "index offset":
                    archive.write_bytes(body)
                else:
                    write_index(archive, body, index)
                self.assert_refused(self.check())

    def test_a_truncated_index_is_refused(self):
        body, index, _ = xp3({"startup.tjs": STARTUP, "a.ks": b"x" * 5000})
        write_index(self.game / "data.xp3", body, index, cut=20)
        self.assert_refused(self.check())

    def test_a_file_inflates_no_further_than_its_size(self):
        bomb = zlib.compress(b"\0" * (50 << 20))
        files = {"startup.tjs": STARTUP}
        body, index, _ = xp3(files, xor=True)
        offset = len(body)
        index += file_entry("movie/op.mpg", struct.pack("<IQQQ", 1, offset, 100, len(bomb)))
        write_index(self.game / "data.xp3", body + bomb, index)
        result = run_prep(self.game, limit=512 << 20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.game / "data" / "movie" / "op.mpg").stat().st_size, 100)
        self.assertEqual([p for p in (self.game / "data").rglob("*") if p.is_file()
                          and p.name != "default.ttf" and p.stat().st_size > 1000], [])

    def test_an_old_archive_whose_first_file_looks_like_a_new_header(self):
        # Data right after the 19-byte header, starting 01 00 00 00: the
        # place KiriKiri 2.28's header has its flag.
        first = b"\x01\x00\x00\x00" + b"\x80" * 20
        write_xp3(self.game / "data.xp3", {"a.bin": first, "startup.tjs": STARTUP}, pad=False)
        result = self.check()
        self.assertEqual((result.returncode, result.stdout), (0, "plain\n"), result.stderr)

    def test_a_folder_named_like_an_option_is_a_folder(self):
        for name in ("-MyGame", "--reset", "--help"):
            with self.subTest(name=name):
                folder = self.base / name
                folder.mkdir()
                write_xp3(folder / "data.xp3", {"startup.tjs": STARTUP})
                result = run_prep("--check", "--", name, cwd=self.base)
                self.assertEqual((result.returncode, result.stdout), (0, "plain\n"), result.stderr)
        # --check and --reset together are refused, not taken as a reset.
        result = run_prep("--check", "--reset", "--", "-MyGame", cwd=self.base)
        self.assertEqual(result.returncode, 2)

    # ---- telling a scheme apart -------------------------------------------

    def kind(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_utf16_script_xored_with_key_1_is_xored(self):
        # FF FE ^ 01 is FE FF: a byte order mark either way round.
        script = "﻿// 起動\r\nKAGLoadScript(\"Initialize.tjs\");\r\n".encode("utf-16-le")
        write_xp3(self.game / "data.xp3", {"startup.tjs": script}, xor=True,
                  keys={"startup.tjs": 0x101})
        self.assertEqual(self.kind(), "xored")

    def test_ascii_script_xored_with_key_7_is_xored(self):
        # CR and LF swap, and printable ASCII stays printable.
        script = b"var a = 1;\r\nKAGLoadScript(\"Initialize.tjs\");\r\n"
        self.assertNotIn(b"x", script)
        for xor in (True, False):
            with self.subTest(xor=xor):
                write_xp3(self.game / "data.xp3", {"startup.tjs": script}, xor=xor,
                          keys={"startup.tjs": 0x107})
                self.assertEqual(self.kind(), "xored" if xor else "plain")

    def test_startup_without_a_key_does_not_decide_a_repack(self):
        files = {"startup.tjs": STARTUP, "bg.png": PNG, "fg.png": PNG, "a.ks": b"@wait time=1\r\n"}
        write_xp3(self.game / "data.xp3", files, xor=True, keys={"startup.tjs": 0x100})
        self.assertEqual(self.kind(), "xored")

    def test_a_patch_in_another_cipher_is_refused(self):
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP, "bg.png": PNG})
        noise = bytes((i * 167 + 13) % 256 for i in range(400))
        write_xp3(self.game / "patch.xp3", {"bg2.png": noise, "fg.png": noise})
        self.assert_refused(self.check())

    # ---- where the engine runs -----------------------------------------------

    def test_archives_hidden_by_an_earlier_run_are_unpacked_even_when_plain(self):
        # An update from a XORed repack to a plain release: /game still has the
        # old whiteout, and the old unpacked tree.
        install = self.base / "install"
        install.mkdir()
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP, "a.ks": b"old\r\n"}, xor=True)
        self.assertEqual(self.prepare(install), str(self.game / "data"))
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP, "a.ks": b"new\r\n"})
        os.utime(install / "data.xp3", ns=(1, 1))
        self.assertEqual(self.prepare(install), str(self.game / "data"))
        self.assertEqual((self.game / "data" / "a.ks").read_bytes(), b"new\r\n")
        # Once, not on every launch.
        (self.game / "data" / "a.ks").write_bytes(b"left alone")
        self.assertEqual(self.prepare(install), str(self.game / "data"))
        self.assertEqual((self.game / "data" / "a.ks").read_bytes(), b"left alone")

    def test_a_stray_loose_startup_beside_a_plain_archive_runs_the_archive(self):
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP})
        (self.game / "data").mkdir()
        (self.game / "data" / "startup.tjs").write_bytes(b"// stray\r\n")
        self.assertEqual(self.prepare(), str(self.game / "data.xp3"))
        # And the stamp says the same on the next run.
        self.assertEqual(self.prepare(), str(self.game / "data.xp3"))

    def test_launcher_runs_what_the_prep_names(self):
        game = read_text(repo_path("sandbox-game"))
        self.assertIn('run="$(python3 -I "$prep" --install "$install" -- "$game")"', game)
        self.assertIn('exec /game/krkrsdl3 "$run" "$@"', game)

    # ---- writing inside a sandbox the game has written to ----------------------

    def test_a_game_folder_replaced_by_a_link_is_not_prepared(self):
        # Of a game one folder down, the folder itself is in the overlay.
        install = self.base / "install"
        install.mkdir()
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP}, xor=True)
        outside = self.base / "outside"
        outside.mkdir()
        (outside / prep.STAMP).write_text("{}")
        self.game.rmdir()
        self.game.symlink_to(outside)
        for args in (("--install", install), ("--reset",)):
            with self.subTest(args=args):
                result = run_prep(*args, self.game)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("link", result.stderr)
                self.assertEqual(os.listdir(outside), [prep.STAMP])
        # The host's own folder may be reached through one.
        shutil.copy2(install / "data.xp3", outside)
        self.assertEqual(run_prep("--check", self.game).returncode, 0)

    def test_unpacking_follows_no_link_the_game_left(self):
        outside = self.base / "outside"
        outside.mkdir()
        install = self.base / "install"
        install.mkdir()
        write_xp3(install / "data.xp3", {"startup.tjs": STARTUP, "scenario/a.ks": b"a\r\n"}, xor=True)
        self.prepare(install)
        shutil.rmtree(self.game / "data" / "scenario")
        (self.game / "data" / "scenario").symlink_to(outside)
        (self.game / "data" / "startup.tjs").unlink()
        (self.game / "data" / "startup.tjs").symlink_to(outside / "startup.tjs")
        os.utime(install / "data.xp3", ns=(1, 1))
        with self.assertRaises(prep.Failure):
            self.prepare(install)
        self.assertEqual(list(outside.iterdir()), [])

    def test_files_put_in_place_replace_links_and_fifos(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.fonts / "VL-PGothic-Regular.ttf").write_bytes(b"font")
        (self.game / "Game.cf").write_bytes(b"cf")
        (self.game / "startup.tjs").write_bytes(STARTUP)
        (self.game / "system").mkdir()
        os.mkfifo(self.game / "system" / "AfterInit.tjs")
        (self.game / "default.ttf").symlink_to(outside / "font")
        (self.game / ".cf").symlink_to(outside / "cf")
        (self.game / prep.STAMP).symlink_to(outside / "stamp")
        self.prepare()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual((self.game / "default.ttf").read_bytes(), b"font")
        self.assertEqual((self.game / ".cf").read_bytes(), b"cf")
        self.assertFalse((self.game / prep.STAMP).is_symlink())

    def test_saves_are_not_moved_through_a_linked_data_folder(self):
        elsewhere = self.base / "elsewhere"
        (elsewhere / "savedata").mkdir(parents=True)
        (elsewhere / "startup.tjs").write_bytes(STARTUP)
        (elsewhere / "savedata" / "keep.bmp").write_bytes(b"keep")
        (self.game / "data").symlink_to(elsewhere)
        with contextlib.redirect_stdout(io.StringIO()):
            with prep.Folder(str(self.game)) as fd:
                prep.share_saves(fd)
        self.assertEqual((elsewhere / "savedata" / "keep.bmp").read_bytes(), b"keep")
        self.assertFalse((elsewhere / "savedata").is_symlink())

    def test_saves_in_a_folder_overlayfs_cannot_rename_are_moved_piece_by_piece(self):
        write_xp3(self.game / "data.xp3", {"startup.tjs": STARTUP}, xor=True)
        proton = self.game / "savedata"
        (proton / "slot1").mkdir(parents=True)
        (proton / "slot1" / "data0.bmp").write_bytes(b"old proton")
        os.utime(proton / "slot1", ns=(1, 1))
        native = self.game / "data" / "savedata"
        (native / "slot1").mkdir(parents=True)
        (native / "slot1" / "data0.bmp").write_bytes(b"save")
        rename = os.rename
        def lower_layer(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
            info = os.stat(src, dir_fd=src_dir_fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode) and os.path.basename(src) == "slot1":
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        with patch.object(prep.os, "rename", lower_layer):
            self.prepare()
        self.assertEqual((self.game / "savedata" / "slot1" / "data0.bmp").read_bytes(), b"save")
        self.assertEqual((self.game / "savedata" / "slot1.proton" / "data0.bmp").read_bytes(),
                         b"old proton")
        self.assertTrue(native.is_symlink())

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
