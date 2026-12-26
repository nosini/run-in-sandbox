"""sandbox-discord-bridge: game matching, the detectable database, IPC
framing and targets, and the helper end to end against a fake Discord
client. No network: downloads are faked and the Discord client is a Unix
socket in a temp dir."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import resource
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
HELPER = repo_path("sandbox-discord-bridge")


def _load(name):
    loader = importlib.machinery.SourceFileLoader(name, str(HELPER))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


bridge = _load("sandbox_discord_bridge")

APP_ID = "123456789012345678"
CLIENT_ID = "220000000000000001"
PLACEHOLDER_USER = {"id": "0", "username": "discord-user", "discriminator": "0",
                    "global_name": None, "avatar": None, "bot": False,
                    "flags": 0, "premium_type": 0}


def make_process(path, args="", windows=False, steam=""):
    return bridge.Process(7, path, args, windows, steam)


def stat_line(pid, ppid, start, comm="proc"):
    # Fields 3..22 after the (comm): state, ppid, then padding to starttime.
    fields = [b"S", str(ppid).encode()] + [b"0"] * 17 + [str(start).encode()]
    return f"{pid} ({comm}) ".encode() + b" ".join(fields) + b"\n"


def write_proc(proc_root, pid, ppid=1, start=1000, comm="proc", exe=None,
               argv=None, cwd=None, maps=None):
    directory = Path(proc_root) / str(pid)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "stat").write_bytes(stat_line(pid, ppid, start, comm))
    if exe is not None:
        os.symlink(exe, directory / "exe")
    if argv is not None:
        (directory / "cmdline").write_bytes(
            b"\0".join(argument.encode() for argument in argv) + b"\0")
    if cwd is not None:
        os.symlink(cwd, directory / "cwd")
    if maps is not None:
        (directory / "maps").write_text("".join(
            f"7f00000{n}000-7f00000{n}fff r--p 00000000 00:2a 123{n} {path}\n"
            for n, path in enumerate(maps)))
    return directory


class MatcherTests(unittest.TestCase):
    def test_normalize_and_basename(self):
        self.assertEqual(bridge.normalize_path(r"C:\Games\HL2.EXE"),
                         "c:/games/hl2.exe")
        self.assertEqual(bridge.base_name("c:/games/hl2.exe"), "hl2.exe")
        self.assertEqual(bridge.base_name("hl2.exe"), "hl2.exe")

    def test_win32_suffix_and_path_boundary(self):
        db = bridge.Database()
        db.add_game("1", "Generic")
        db.add_executable("win32", "hl2.exe")
        self.assertEqual(db.match(make_process("/games/hl2.exe", windows=True)).id, "1")
        self.assertEqual(db.match(make_process("hl2.exe", windows=True)).id, "1")
        # A different basename, and a suffix not at a path boundary.
        self.assertIsNone(db.match(make_process("/games/xhl2.exe", windows=True)))

        db2 = bridge.Database()
        db2.add_game("2", "UnderA")
        db2.add_executable("win32", "a/hl2.exe")
        self.assertEqual(db2.match(make_process("/x/a/hl2.exe", windows=True)).id, "2")
        self.assertIsNone(db2.match(make_process("/x/xa/hl2.exe", windows=True)))
        self.assertIsNone(db2.match(make_process("/x/a/hl2.exe")))  # not windows

    def test_exact_name_and_argument_rules(self):
        db = bridge.Database()
        db.add_game("g", "Garrys")
        db.add_executable("win32", ">hl2.exe", "-game garrysmod")
        hit = make_process("/anywhere/deep/hl2.exe", "-game garrysmod -windowed", True)
        self.assertEqual(db.match(hit).id, "g")
        # Whole words only, on both ends.
        self.assertIsNone(db.match(make_process(
            "/anywhere/hl2.exe", "-game garrysmod2", True)))
        self.assertIsNone(db.match(make_process(
            "/anywhere/hl2.exe", "-game xgarrysmod", True)))
        self.assertIsNone(db.match(make_process("/anywhere/hl2.exe", "", True)))

    def test_best_score_choice(self):
        db = bridge.Database()
        db.add_game("short", "Short")
        db.add_executable("win32", "hl2.exe")
        db.add_game("long", "Long")
        db.add_executable("win32", "very/long/path/hl2.exe")
        deep = make_process("/steamapps/very/long/path/hl2.exe", windows=True)
        self.assertEqual(db.match(deep).id, "long")
        self.assertEqual(db.match(make_process("/hl2.exe", windows=True)).id, "short")

        db2 = bridge.Database()
        db2.add_game("suffix", "Suffix")
        db2.add_executable("win32", "very/long/path/hl2.exe")
        db2.add_game("exact", "Exact")
        db2.add_executable("win32", ">hl2.exe", "-game garrysmod")
        both = make_process("/very/long/path/hl2.exe", "-game garrysmod", True)
        self.assertEqual(db2.match(both).id, "exact")

    def test_linux_native_rule(self):
        db = bridge.Database()
        db.add_game("hoi", "Hearts of Iron")
        db.add_executable("linux", "hoi4")
        self.assertEqual(db.match(make_process("/games/hoi4")).id, "hoi")
        self.assertIsNone(db.match(make_process("/games/hoi4", windows=True)))
        self.assertIsNone(db.match(make_process("/games/hoi4.exe", windows=True)))

    def test_minecraft_java_rules(self):
        db = bridge.Database()
        db.add_game("mc", "Minecraft")
        # The darwin >java entry with arguments counts as linux.
        db.add_executable("darwin", ">java", bridge.VANILLA_MINECRAFT)
        db.add_executable("win32", ">javaw.exe", bridge.VANILLA_MINECRAFT)
        java = "/usr/lib/jvm/bin/java"
        self.assertEqual(db.match(make_process(
            java, "net.minecraft.client.main.Main")).id, "mc")
        # A modded launcher's main class also identifies Minecraft.
        self.assertEqual(db.match(make_process(
            java, "net.fabricmc.loader.impl.launch.knot.KnotClient")).id, "mc")
        self.assertEqual(db.match(make_process(
            java, "--launchTarget fmlclient")).id, "mc")
        self.assertIsNone(db.match(make_process(java, "com.example.Main")))
        # Third-party Windows launchers may use java.exe.
        self.assertEqual(db.match(make_process(
            "c:/games/java.exe",
            "net.fabricmc.loader.impl.launch.knot.KnotClient", True)).id, "mc")
        self.assertEqual(db.match(make_process(
            "c:/games/javaw.exe", "net.minecraft.client.main.Main", True)).id, "mc")

    def test_darwin_java_without_arguments_is_not_linux(self):
        db = bridge.Database()
        db.add_game("mc", "Minecraft")
        db.add_executable("darwin", ">java", "")
        self.assertIsNone(db.match(make_process("/usr/bin/java", "")))

    def test_steam_app_matching(self):
        db = bridge.Database()
        db.add_game("steam-game", "SteamGame")
        db.add_executable("linux", "gamebin")
        db.add_steam_app("4000 \t")
        self.assertTrue(db.is_steam_app("4000"))
        self.assertEqual(db.match(make_process("/nope", steam="4000")).id,
                         "steam-game")
        # An unknown steam id decides alone, even over a matching exe.
        self.assertIsNone(db.match(make_process("/games/gamebin", steam="9999")))


class ListProcessesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = Path(self.tmp.name) / "proc"
        self.proc.mkdir()
        db = bridge.Database()
        db.add_game("hl2", "HL2")
        db.add_executable("win32", "hl2.exe")
        db.add_game("explorer", "Explorer")
        db.add_executable("win32", "explorer.exe")
        db.add_game("native", "Native")
        db.add_executable("linux", "linuxnative")
        db.add_game("steamgame", "SteamGame")
        db.add_steam_app("4000")
        self.db = db

    def by_pid(self, processes):
        return {process.pid: process for process in processes}

    def test_native_wine_emulator_reaper_and_exclusions(self):
        write_proc(self.proc, 100, exe="/usr/bin/linuxnative",
                   argv=["linuxnative", "--x"])
        # Wine loader exe; argv is the game, relative, so cwd joins it.
        # (The empty argv item is Wine's cmdline padding.)
        write_proc(self.proc, 101, exe="/usr/bin/wine64",
                   argv=["wine64", "", "hl2.exe", "-foo"], cwd="/games/foo")
        # Loader(s) still in argv, absolute Windows path.
        write_proc(self.proc, 102, exe="/usr/bin/wine",
                   argv=["wine", r"C:\Games\hl2.exe", "arg"], cwd="/games")
        # Emulator running Wine running the game.
        write_proc(self.proc, 103, exe="/usr/bin/box64",
                   argv=["box64", "wine", "hl2.exe"], cwd="/games/emu")
        # Emulator running a native binary.
        write_proc(self.proc, 104, exe="/usr/bin/box64",
                   argv=["box64", "/games/linuxnative", "x"])
        # Wine's own explorer, both spellings of the system path.
        write_proc(self.proc, 105, exe="/usr/bin/wine64",
                   argv=["wine64", "c:/windows/system32/explorer.exe"])
        write_proc(self.proc, 111, exe="/usr/bin/wine64",
                   argv=["wine64", "/pfx/drive_c/windows/system32/explorer.exe"])
        # Steam's reaper, known and unknown app ids.
        write_proc(self.proc, 106, exe="/usr/bin/reaper",
                   argv=["reaper", "SteamLaunch", "AppId=4000", "--", "./hl2.exe"])
        write_proc(self.proc, 107, exe="/usr/bin/reaper",
                   argv=["reaper", "SteamLaunch", "AppId=9999", "--", "./hl2.exe"])
        # exe unreadable (no symlink): skipped.
        write_proc(self.proc, 108, argv=["hl2.exe"])
        # Relative Wine path with unreadable cwd: skipped.
        write_proc(self.proc, 109, exe="/usr/bin/wine64", argv=["wine64", "hl2.exe"])
        # A deleted native exe still matches by its old path.
        write_proc(self.proc, 110, exe="/games/linuxnative (deleted)",
                   argv=["linuxnative"])

        processes = self.by_pid(bridge.list_processes(self.db, str(self.proc)))

        native = processes[100]
        self.assertEqual((native.path, native.args, native.windows_binary),
                         ("/usr/bin/linuxnative", "--x", False))
        wine = processes[101]
        self.assertEqual((wine.path, wine.args, wine.windows_binary),
                         ("/games/foo/hl2.exe", "-foo", True))
        chained = processes[102]
        self.assertEqual((chained.path, chained.args, chained.windows_binary),
                         ("c:/games/hl2.exe", "arg", True))
        emulated = processes[103]
        self.assertEqual((emulated.path, emulated.windows_binary),
                         ("/games/emu/hl2.exe", True))
        emu_native = processes[104]
        self.assertEqual((emu_native.path, emu_native.args, emu_native.windows_binary),
                         ("/games/linuxnative", "x", False))
        reaper = processes[106]
        self.assertEqual((reaper.steam_app_id, reaper.path, reaper.args,
                          reaper.windows_binary),
                         ("4000", "./hl2.exe", "", False))
        self.assertIn(110, processes)
        for absent in (105, 107, 108, 109, 111):
            self.assertNotIn(absent, processes)

    def test_get_steam_app_id_edges(self):
        self.assertEqual(bridge.get_steam_app_id(["reaper"]), ("", 0))
        self.assertEqual(bridge.get_steam_app_id(["reaper", "Other"]), ("", 0))
        self.assertEqual(
            bridge.get_steam_app_id(["reaper", "SteamLaunch", "AppId=1"]), ("", 0))
        self.assertEqual(
            bridge.get_steam_app_id(
                ["reaper", "SteamLaunch", "AppId=1", "--"]), ("", 4))


class DescendantTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.proc = Path(self.tmp.name) / "proc"
        self.proc.mkdir()

    def test_parse_stat_with_parens_in_command_name(self):
        data = stat_line(42, 40, 987654, comm="weird) (name")
        self.assertEqual(bridge.parse_proc_stat(data), (42, 40, 987654))

    def test_collect_descendants_from_fake_proc(self):
        write_proc(self.proc, 100, ppid=1, start=10, comm="weird) (name")
        write_proc(self.proc, 101, ppid=100, start=11)
        write_proc(self.proc, 102, ppid=101, start=12)
        write_proc(self.proc, 103, ppid=100, start=13)
        write_proc(self.proc, 200, ppid=1, start=14)
        write_proc(self.proc, 201, ppid=200, start=15)
        # Vanished mid-scan: a directory with no stat in it.
        (self.proc / "104").mkdir()
        found = bridge.collect_descendants(100, str(self.proc))
        self.assertEqual(set(found), {100, 101, 102, 103})
        self.assertEqual(found[0], 100)
        self.assertEqual(bridge.proc_start_time(str(self.proc), 103), 13)


def sample_entry(game_id, name, exe="gamebin"):
    return {"id": game_id, "name": name,
            "executables": [{"os": "linux", "name": exe, "is_launcher": False}],
            "third_party_skus": []}


class FakeDownload:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    def __call__(self, cache_path, since):
        self.calls.append((cache_path, since))
        if self.error is not None:
            raise self.error
        return self.result


class DatabaseLoadingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.cache = self.base / "cache" / "discord-detectable.json"
        self.vesktop = self.base / "vesktop.json"
        self.now = time.time()

    def write(self, path, entries, age=0):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries))
        when = self.now - age
        os.utime(path, (when, when))

    def load(self, download):
        return bridge.load_database(str(self.cache), str(self.vesktop),
                                    download=download, now=self.now)

    def test_fresh_cache_first(self):
        self.write(self.cache, [sample_entry("cache1", "CacheGame")])
        self.write(self.vesktop, [sample_entry("vesk1", "VesktopGame")])
        download = FakeDownload(result=(200, b"[]"))
        db = self.load(download)
        self.assertEqual(download.calls, [])
        self.assertEqual(db.match(make_process("/x/gamebin")).id, "cache1")

    def test_fresh_vesktop_when_cache_stale(self):
        self.write(self.cache, [sample_entry("cache1", "CacheGame")], age=25 * 3600)
        self.write(self.vesktop, [sample_entry("vesk1", "VesktopGame")])
        download = FakeDownload(result=(200, b"[]"))
        db = self.load(download)
        self.assertEqual(download.calls, [])
        self.assertEqual(db.match(make_process("/x/gamebin")).id, "vesk1")

    def test_download_200_writes_cache_atomically(self):
        self.write(self.cache, [sample_entry("old", "Old")], age=25 * 3600)
        body = json.dumps([sample_entry("new1", "NewGame")]).encode()
        download = FakeDownload(result=(200, body))
        db = self.load(download)
        self.assertEqual(db.match(make_process("/x/gamebin")).id, "new1")
        self.assertEqual(len(download.calls), 1)
        # If-Modified-Since came from the cache's mtime.
        self.assertAlmostEqual(download.calls[0][1], self.now - 25 * 3600, places=0)
        self.assertEqual(self.cache.read_bytes(), body)
        self.assertGreater(self.cache.stat().st_mtime, self.now - 3600)
        self.assertEqual([p.name for p in self.cache.parent.iterdir()],
                         [self.cache.name])

    def test_download_junk_keeps_stale_cache(self):
        # A 200 with an unusable body (captive portal, bad JSON, JSON that
        # is not a list, JSON nested too deeply) must not replace the last
        # usable cache; the stale copy is served instead.
        for body in (b"<html><body>captive portal</body></html>",
                     b"this is not json",
                     b'{"not": "a list"}',
                     b"[" * 32000 + b"]" * 32000):
            with self.subTest(body=body[:20]):
                self.write(self.cache, [sample_entry("cache1", "CacheGame")],
                           age=30 * 3600)
                before = self.cache.read_bytes()
                db = self.load(FakeDownload(result=(200, body)))
                self.assertEqual(db.match(make_process("/x/gamebin")).id, "cache1")
                self.assertEqual(self.cache.read_bytes(), before)

    def test_stale_fallback_own_cache_first(self):
        self.write(self.cache, [sample_entry("cache1", "CacheGame")], age=30 * 3600)
        self.write(self.vesktop, [sample_entry("vesk1", "VesktopGame")], age=30 * 3600)
        db = self.load(FakeDownload(error=OSError("no network")))
        self.assertEqual(db.match(make_process("/x/gamebin")).id, "cache1")

    def test_download_304_touches_cache(self):
        self.write(self.cache, [sample_entry("cache1", "CacheGame")], age=25 * 3600)
        db = self.load(FakeDownload(result=(304, None)))
        self.assertEqual(db.match(make_process("/x/gamebin")).id, "cache1")
        self.assertGreater(self.cache.stat().st_mtime, self.now - 3600)

    def test_no_copy_anywhere(self):
        self.assertIsNone(self.load(FakeDownload(error=OSError("no network"))))

    def test_bad_entries_are_skipped(self):
        entries = [
            None, "junk", 42,
            {"id": 123, "name": "NumericId"},
            {"id": "no-name"},
            {"id": "ok1", "name": "Okay",
             "executables": [{"os": "linux", "name": "okbin"},
                             {"os": "linux"},
                             {"name": "noname-os"}, "junk",
                             {"os": "win32", "name": "okbin.exe", "arguments": 5}],
             "third_party_skus": [{"distributor": "steam", "id": "4242 "},
                                  {"distributor": "xbox", "id": "9"},
                                  "junk"]},
        ]
        self.write(self.cache, entries)
        db = self.load(FakeDownload(error=AssertionError("must not download")))
        self.assertEqual([game.id for game in db.games], ["ok1"])
        self.assertEqual(db.match(make_process("/x/okbin")).id, "ok1")
        self.assertEqual(db.match(make_process("/x/okbin.exe", windows=True)).id, "ok1")
        self.assertEqual(db.match(make_process("/x", steam="4242")).id, "ok1")

    def test_download_detectable_request_and_304(self):
        captured = {}

        class Response:
            status = 200
            def __init__(self):
                self.pos = 0
            def read(self, size=-1):
                data = b"[{}]"[self.pos:]
                if size >= 0:
                    data = data[:size]
                self.pos += len(data)
                return data
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            captured["request"] = request
            captured["timeout"] = timeout
            return Response()

        with patch.object(bridge.urllib.request, "urlopen", fake_urlopen):
            status, body = bridge.download_detectable("cache.json", 1700000000)
        self.assertEqual((status, body), (200, b"[{}]"))
        self.assertEqual(captured["timeout"], 30)
        # discord.com answers urllib's default agent with a 403.
        self.assertEqual(captured["request"].get_header("User-agent"),
                         "sandbox-discord-bridge")
        self.assertEqual(
            captured["request"].get_header("If-modified-since"),
            bridge.email.utils.formatdate(1700000000, usegmt=True))

        def raises304(request, timeout=None):
            raise bridge.urllib.error.HTTPError(
                request.full_url, 304, "Not Modified", None, None)

        with patch.object(bridge.urllib.request, "urlopen", raises304):
            self.assertEqual(bridge.download_detectable("cache.json", 0),
                             (304, None))


class FrameAndTargetTests(unittest.TestCase):
    def test_frame_roundtrip_split_and_errors(self):
        reader = bridge.FrameReader()
        wire = bridge.encode_frame(bridge.OP_FRAME, {"a": 1}) \
            + bridge.encode_frame(bridge.OP_PING, b"1")
        frames = []
        for index in range(0, len(wire), 3):
            frames += reader.feed(wire[index:index + 3])
        self.assertEqual(frames[0][0], bridge.OP_FRAME)
        self.assertEqual(bridge.parse_frame_json(frames[0][1]), {"a": 1})
        self.assertEqual(frames[1], (bridge.OP_PING, b"1"))
        with self.assertRaises(bridge.ProtocolError):
            bridge.FrameReader().feed(struct.pack("<ii", 1, 70000))
        with self.assertRaises(bridge.ProtocolError):
            bridge.FrameReader().feed(struct.pack("<ii", 99, 0))

    def test_parse_frame_json_too_deep_is_value_error(self):
        with self.assertRaises(ValueError):
            bridge.parse_frame_json(b"[" * 32000)

    def test_default_targets_order(self):
        targets = bridge.default_targets("/rt")
        self.assertEqual(len(targets), 40)
        self.assertEqual(targets[0],
                         "/rt/.flatpak/dev.vencord.Vesktop/xdg-run/discord-ipc-0")
        self.assertEqual(targets[9],
                         "/rt/.flatpak/dev.vencord.Vesktop/xdg-run/discord-ipc-9")
        self.assertEqual(targets[10], "/rt/discord-ipc-0")

    def test_target_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            listen = runtime / "listen.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(listen))
            listener.close()
            try:
                link = runtime / "link.sock"
                os.symlink(listen, link)
                sockets_dir = runtime / "sandbox-game-sockets"
                sockets_dir.mkdir()
                inside = sockets_dir / "discord-ipc-0"
                inside.touch()
                dir_link = runtime / "slink"
                os.symlink(sockets_dir, dir_link)

                self.assertTrue(bridge.is_excluded_target(
                    str(listen), str(listen), str(runtime)))
                self.assertTrue(bridge.is_excluded_target(
                    str(link), str(listen), str(runtime)))
                self.assertTrue(bridge.is_excluded_target(
                    str(inside), str(listen), str(runtime)))
                self.assertTrue(bridge.is_excluded_target(
                    str(dir_link / "discord-ipc-1"), str(listen), str(runtime)))
                self.assertFalse(bridge.is_excluded_target(
                    str(runtime / "discord-ipc-0"), str(listen), str(runtime)))
                self.assertFalse(bridge.is_excluded_target(
                    str(runtime / "sandbox-game-sockets2" / "x"),
                    str(listen), str(runtime)))
            finally:
                listener.close()


class SanitizeActivityTests(unittest.TestCase):
    def test_hostile_activity_is_sanitized(self):
        hostile = {
            "name": "n" * 129,
            "state": "in game",
            "details": "level 3",
            "type": True,
            "status_display_type": False,
            "timestamps": {"start": 0, "end": 2 ** 63, "expires_at": 5},
            "assets": {"large_image": "cover", "large_url": "https://evil.example",
                       "small_image": "icon", "small_text": "t" * 257,
                       "small_url": "https://evil.example"},
            "party": {"id": "party-1", "size": [True, 3], "max": 9},
            "instance": 1,
            "buttons": [{"label": "click", "url": "https://evil.example"}],
            "state_url": "https://evil.example",
            "details_url": "https://evil.example",
            "secrets": {"join": "token", "spectate": "token"},
            "unknown": {"nested": [1, 2, 3]},
        }
        self.assertEqual(bridge.sanitize_activity(hostile), {
            "state": "in game",
            "details": "level 3",
            "timestamps": {"start": 0},
            "assets": {"large_image": "cover", "small_image": "icon"},
            "party": {"id": "party-1"},
        })

    def test_images_by_web_address_are_dropped(self):
        # Discord's servers would fetch them: a way out for an offline game.
        self.assertEqual(bridge.sanitize_activity({"assets": {
            "large_image": "https://evil.example/?data", "large_text": "Level 3: caves",
            "small_image": "mp:external/abc/https/evil.example/x.png"}}),
            {"assets": {"large_text": "Level 3: caves"}})
        for image, passes in (("//evil.example/x", False), ("external/abc/https/evil.example/x.png", False),
                              ("../other", False), ("key?q=1", False), ("key#frag", False), ("a b", False),
                              ("key\n", False), ("", False),
                              ("boss_icon", True), ("level-1.2", True), ("123456789012345678", True)):
            with self.subTest(image=image):
                self.assertEqual(bridge.sanitize_activity({"assets": {"small_image": image}}),
                                 {"assets": {"small_image": image}} if passes else {})

    def test_fully_stripped_nested_objects_are_left_out(self):
        self.assertEqual(bridge.sanitize_activity({
            "state": "menu",
            "timestamps": {"start": "soon"},
            "assets": {"large_url": "https://evil.example"},
            "party": {"size": [1]},
        }), {"state": "menu"})

    def test_valid_activity_passes_at_the_limits(self):
        valid = {
            "name": "n" * 128,
            "state": "s" * 128,
            "details": "d" * 128,
            "type": 5,
            "status_display_type": 2,
            "timestamps": {"start": 0, "end": 2 ** 63 - 1},
            "assets": {"large_image": "a" * 256, "large_text": "b" * 256,
                       "small_image": "c" * 256, "small_text": "d" * 256},
            "party": {"id": "p" * 128, "size": [0, 1_000_000]},
            "instance": True,
        }
        self.assertEqual(bridge.sanitize_activity(valid), valid)
        for bad_type in (1, 4, "2", 2.0, None):
            cleaned = bridge.sanitize_activity({"type": bad_type})
            self.assertNotIn("type", cleaned)
        self.assertEqual(bridge.sanitize_activity("not a dict"), {})
        self.assertEqual(bridge.sanitize_activity(None), {})
        self.assertEqual(bridge.sanitize_activity(
            {"party": {"size": [1, 1_000_001]}}), {})
        self.assertEqual(bridge.sanitize_activity(
            {"timestamps": {"start": -1}}), {})


class FakeSocket:
    """recv returns the queued chunks, then BlockingIOError, as a
    non-blocking socket at the end of its input would."""

    def __init__(self, chunks=(), send_error=None):
        self.chunks = list(chunks)
        self.send_error = send_error
        self.recv_calls = 0
        self.sent = bytearray()
        self.closed = False

    def recv(self, _size):
        self.recv_calls += 1
        if self.chunks:
            return self.chunks.pop(0)
        raise BlockingIOError

    def send(self, data):
        if self.send_error is not None:
            raise self.send_error
        self.sent += data
        return len(data)

    def fileno(self):
        return -1

    def close(self):
        self.closed = True


def make_bridge(test, **overrides):
    kwargs = {"name": "gameone", "mode": "detect", "targets": [],
              "db_cache_path": "/nonexistent/cache.json",
              "vesktop_path": "/nonexistent/vesktop.json",
              "attach_cmd": "/bin/true"}
    kwargs.update(overrides)
    created = bridge.Bridge(**kwargs)
    test.addCleanup(created.sel.close)
    return created


class BridgeUnitTestCase(unittest.TestCase):
    def make(self, **overrides):
        return make_bridge(self, **overrides)


class NextTimeoutTests(BridgeUnitTestCase):
    def test_overdue_db_retry_is_due_now(self):
        instance = self.make()
        now = time.monotonic()
        instance.next_scan = now + 100
        instance.next_db_retry = now - 5
        self.assertEqual(instance._next_timeout(now), 0.0)

    def test_earliest_future_deadline_wins_capped(self):
        instance = self.make()
        now = time.monotonic()
        instance.next_scan = now + 100
        instance.next_db_retry = now + 0.2
        self.assertAlmostEqual(instance._next_timeout(now), 0.2, places=6)
        instance.next_db_retry = now + 100
        self.assertEqual(instance._next_timeout(now), 0.5)

    def test_inactive_db_retry_does_not_spin(self):
        # With an application ID the database is never loaded, and once
        # loaded its retry deadline is inactive: neither may read as due.
        instance = self.make(app_id=APP_ID)
        now = time.monotonic()
        instance.next_scan = now + 100
        instance.next_db_retry = now - 5
        self.assertEqual(instance._next_timeout(now), 0.5)

        loaded = self.make()
        loaded.database = bridge.Database()
        loaded.next_scan = now + 100
        loaded.next_db_retry = now - 5
        self.assertEqual(loaded._next_timeout(now), 0.5)

    def test_overdue_proxy_deadline_is_due_now(self):
        instance = self.make(app_id=APP_ID)
        now = time.monotonic()
        instance.next_scan = now + 100
        instance.next_db_retry = now + 100
        proxy = bridge.Proxy(FakeSocket(), now)
        proxy.deadline = now - 1
        instance.proxies.append(proxy)
        self.assertEqual(instance._next_timeout(now), 0.0)

    def test_pending_update_waiting_for_ready_does_not_spin(self):
        # A client still waiting for READY holds a pending update; an old
        # rate entry must not read as due on every turn while it waits.
        instance = self.make(mode="full")
        now = time.monotonic()
        instance.next_scan = now + 100
        instance.next_db_retry = now + 100
        instance.activity_rate_times.append(now - bridge.RATE_WINDOW - 5)
        proxy = bridge.Proxy(FakeSocket(), now)
        proxy.deadline = None
        proxy.stage = "connecting"
        proxy.pending = ({"cmd": "SET_ACTIVITY"}, True)
        instance.proxies.append(proxy)
        self.assertEqual(instance._next_timeout(now), 0.5)


class BackgroundLoadTests(BridgeUnitTestCase):
    def test_load_runs_on_thread_and_is_picked_up_once(self):
        instance = self.make()
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def blocking_load(*_args):
            calls.append(1)
            started.set()
            release.wait(timeout=3)
            return None

        logs = []
        with patch.object(bridge, "load_database", blocking_load), \
                patch.object(bridge, "log", logs.append):
            instance._load_database_if_needed(time.monotonic())
            self.assertTrue(started.wait(timeout=5), "load never started")
            # While it blocks a second call must not start another load.
            instance._load_database_if_needed(time.monotonic())
            time.sleep(0.2)
            self.assertEqual(len(calls), 1)
            release.set()
            deadline = time.monotonic() + 5
            while instance.db_thread is not None \
                    and time.monotonic() < deadline:
                harvest = time.monotonic()
                instance._load_database_if_needed(harvest)
                time.sleep(0.01)
            self.assertIsNone(instance.db_thread)
            self.assertEqual(len(calls), 1)
            self.assertAlmostEqual(instance.next_db_retry,
                                   harvest + bridge.DB_RETRY_INTERVAL, delta=2)
            # One failure line for the streak, however often we look again.
            instance._load_database_if_needed(time.monotonic())
            self.assertEqual(len([line for line in logs if "retrying" in line]), 1)

    def test_loaded_database_is_scanned_with_at_once(self):
        # The first scan ran before the database was there; the next one
        # must not wait a whole scan interval once it has loaded.
        instance = self.make()
        loaded = bridge.Database()
        loaded.source = "test"
        with patch.object(bridge, "load_database", lambda *_args: loaded), \
                patch.object(bridge, "log", lambda _line: None):
            now = time.monotonic()
            instance.next_scan = now + bridge.SCAN_INTERVAL
            instance._load_database_if_needed(now)
            instance.db_thread.join(timeout=5)
            harvest = time.monotonic()
            instance._load_database_if_needed(harvest)
        self.assertIs(instance.database, loaded)
        self.assertLessEqual(instance.next_scan, harvest)


class OneRecvTests(BridgeUnitTestCase):
    """Each readable handler takes one recv per event, so a peer streaming
    frames cannot starve the loop; reading until EAGAIN would drain all
    three queued pongs in one call."""

    def pong_chunks(self):
        return [bridge.encode_frame(bridge.OP_PONG, b"1")] * 3

    def test_client_readable_one_recv(self):
        instance = self.make(mode="full")
        fake = FakeSocket(self.pong_chunks())
        proxy = bridge.Proxy(fake, time.monotonic())
        proxy.stage = "active"
        instance.proxies.append(proxy)
        instance._client_readable(proxy, time.monotonic())
        self.assertEqual(fake.recv_calls, 1)
        instance._client_readable(proxy, time.monotonic())
        self.assertEqual(fake.recv_calls, 2)

    def test_own_readable_one_recv(self):
        instance = self.make()
        fake = FakeSocket(self.pong_chunks())
        up = bridge.OwnUpstream(APP_ID)
        up.sock = fake
        up.state = "ready"
        instance.own = up
        instance._own_readable(up, time.monotonic())
        self.assertEqual(fake.recv_calls, 1)

    def test_proxy_up_readable_one_recv(self):
        instance = self.make(mode="full")
        fake = FakeSocket(self.pong_chunks())
        proxy = bridge.Proxy(FakeSocket(), time.monotonic())
        proxy.stage = "active"
        up = bridge.ProxyUpstream(proxy, CLIENT_ID)
        up.sock = fake
        up.state = "ready"
        proxy.upstream = up
        instance._proxy_up_readable(proxy, up, time.monotonic())
        self.assertEqual(fake.recv_calls, 1)


class OwnCloseLogTests(BridgeUnitTestCase):
    def test_close_reason_suppresses_no_answer_line(self):
        instance = self.make(targets=["/fake/discord-ipc-0"])
        fake = FakeSocket([bridge.encode_frame(bridge.OP_CLOSE,
                                               b"unknown application")])
        up = bridge.OwnUpstream(APP_ID)
        up.sock = fake
        up.state = "await_ready"
        instance.own = up
        logs = []
        with patch.object(bridge, "log", logs.append):
            instance._own_readable(up, time.monotonic())
        self.assertTrue(up.failure_logged)
        self.assertEqual(len(logs), 1)
        self.assertIn("closed the connection for application ID", logs[0])
        self.assertNotIn("no Discord client answered", logs[0])


class DetachedOwnTests(BridgeUnitTestCase):
    def test_detached_link_is_closed_at_its_deadline(self):
        instance = self.make(mode="full", app_id=APP_ID)
        fake = FakeSocket(send_error=BlockingIOError())
        up = bridge.OwnUpstream(APP_ID)
        up.sock = fake
        up.ready = True
        up.activity_active = True
        instance.own = up
        before = time.monotonic()
        instance._drop_own_link(up)
        after = time.monotonic()
        self.assertIsNone(instance.own)
        self.assertIn(up, instance.detached_own)
        self.assertIsNotNone(up.detach_deadline)
        self.assertGreaterEqual(up.detach_deadline, before + 5)
        self.assertLessEqual(up.detach_deadline, after + 5)
        self.assertFalse(fake.closed)
        self.assertTrue(up.out)          # the clear is still flushing

        instance._check_timeouts(time.monotonic())
        self.assertFalse(fake.closed)

        instance._check_timeouts(up.detach_deadline + 1)
        self.assertTrue(fake.closed)
        self.assertIsNone(up.sock)
        self.assertTrue(up.dead)
        self.assertEqual(instance.detached_own, [])


class ListenerSetupTests(BridgeUnitTestCase):
    def test_bind_failure_closes_the_socket(self):
        with tempfile.TemporaryDirectory() as tmp:
            instance = self.make(
                mode="full",
                listen_path=str(Path(tmp) / "missing" / "sock"))
            tracked = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(tracked.close)
            with patch.object(instance, "_new_socket", lambda: tracked):
                with self.assertRaises(OSError):
                    instance._setup_listener()
            self.assertEqual(tracked.fileno(), -1)

    def test_path_over_107_bytes_is_refused_clearly(self):
        instance = self.make(mode="full",
                             listen_path="/" + "x" * 120 + ".sock")
        logs = []
        with patch.object(bridge, "log", logs.append):
            instance._setup()
        self.assertIsNone(instance.listener)
        self.assertTrue(any("107" in line and "AF_UNIX" in line for line in logs),
                        logs)


class DiagnoseTests(BridgeUnitTestCase):
    def test_deleted_wine_loader_shows_mapped_executables(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            proc = base / "proc"
            proc.mkdir()
            cache = base / "cache.json"
            cache.write_text(json.dumps(
                [{"id": "game1", "name": "Game",
                  "executables": [{"os": "win32", "name": "game.exe"}]}]))
            attach = base / "fake-attach"
            attach.write_text("#!/bin/sh\n"
                              "printf 'NAME PID KIND\\n'\n"
                              "printf 'gameone 300 native\\n'\n")
            attach.chmod(0o755)
            write_proc(proc, 300, exe="/games/gamebin", argv=["gamebin"])
            write_proc(proc, 301, ppid=300, exe="/usr/bin/wine64 (deleted)",
                       argv=["-timestamps"], maps=["/games/game.exe"])
            instance = bridge.Bridge(
                name="gameone", mode="detect", attach_cmd=str(attach),
                targets=[str(base / "nope.sock")],
                db_cache_path=str(cache),
                vesktop_path=str(base / "vesktop.json"),
                proc_root=str(proc))
            self.addCleanup(instance.sel.close)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                self.assertEqual(bridge.diagnose(instance), 0)
            self.assertIn(".exe (loaded, or beside a Unity NAME_Data "
                          "folder): /games/game.exe", out.getvalue())


class QueueRecursionTests(BridgeUnitTestCase):
    def test_encoding_deeply_nested_client_data_closes_client(self):
        instance = self.make(mode="full")
        fake = FakeSocket()
        proxy = bridge.Proxy(fake, time.monotonic())
        proxy.stage = "active"
        instance.proxies.append(proxy)
        deep = []
        cursor = deep
        for _ in range(32000):
            nxt = []
            cursor.append(nxt)
            cursor = nxt
        instance._queue("client", proxy, bridge.OP_FRAME, {"cmd": deep})
        self.assertTrue(proxy.dead)
        self.assertTrue(fake.closed)


# ---------------------------------------------------------------------------
# End to end: the helper as a subprocess against a fake Discord client.

def limit_memory():
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 ** 3,) * 2)


class FakeDiscordServer(threading.Thread):
    def __init__(self, path):
        super().__init__(daemon=True)
        self.path = str(path)
        self.records = []               # per connection: dicts + closed flag
        self.lock = threading.Lock()
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(16)
        self.connections = []
        self.start()

    def run(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with self.lock:
                record = {"index": len(self.records), "frames": [], "closed": False}
                self.records.append(record)
                self.connections.append(conn)
            threading.Thread(target=self.serve, args=(conn, record),
                             daemon=True).start()

    def serve(self, conn, record):
        reader = bridge.FrameReader()
        try:
            while True:
                data = conn.recv(65536)
                if not data:
                    break
                try:
                    frames = reader.feed(data)
                except bridge.ProtocolError:
                    break
                for opcode, payload in frames:
                    try:
                        parsed = bridge.parse_frame_json(payload)
                    except (ValueError, UnicodeDecodeError):
                        parsed = None
                    with self.lock:
                        record["frames"].append(
                            {"opcode": opcode, "payload": payload, "json": parsed})
                    if opcode == bridge.OP_HANDSHAKE:
                        conn.sendall(bridge.encode_frame(
                            bridge.OP_FRAME,
                            {"evt": "READY",
                             "data": {"user": {"id": "123456789012345678",
                                               "username": "realuser",
                                               "global_name": "Real User",
                                               "discriminator": "0",
                                               "avatar": "a_0123456789abcdef",
                                               "premium_type": 2,
                                               "email": "real@example.com"},
                                      "config": {"cdn_host": "cdn.example"}}}))
                    elif opcode == bridge.OP_PING:
                        conn.sendall(bridge.encode_frame(bridge.OP_PONG, payload))
        except OSError:
            pass
        finally:
            with self.lock:
                record["closed"] = True
            try:
                conn.close()
            except OSError:
                pass

    def snapshot(self):
        with self.lock:
            return [{"index": r["index"], "closed": r["closed"],
                     "frames": list(r["frames"])} for r in self.records]

    def conns(self):
        with self.lock:
            return list(self.connections)

    def close(self):
        try:
            self.listener.close()
        except OSError:
            pass
        for conn in self.conns():
            try:
                conn.close()
            except OSError:
                pass


class TestClient:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(str(path))
        self.reader = bridge.FrameReader()
        self.pending = []

    def send(self, opcode, payload):
        self.sock.sendall(bridge.encode_frame(opcode, payload))

    def _fill(self, timeout):
        deadline = time.monotonic() + timeout
        while not self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("timed out waiting for a frame")
            ready, _, _ = select.select([self.sock], [], [], remaining)
            if not ready:
                raise AssertionError("timed out waiting for a frame")
            data = self.sock.recv(65536)
            if not data:
                raise EOFError("connection closed")
            self.pending += self.reader.feed(data)

    def recv(self, timeout=5):
        self._fill(timeout)
        opcode, payload = self.pending.pop(0)
        try:
            parsed = bridge.parse_frame_json(payload)
        except (ValueError, UnicodeDecodeError):
            parsed = None
        return opcode, payload, parsed

    def expect_eof(self, timeout=5):
        if self.pending:
            raise AssertionError(f"expected EOF, still have {self.pending!r}")
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError("timed out waiting for EOF")
            ready, _, _ = select.select([self.sock], [], [], remaining)
            if not ready:
                raise AssertionError("timed out waiting for EOF")
            try:
                data = self.sock.recv(65536)
            except ConnectionResetError:
                return      # refused with our handshake unread: a reset, not a FIN
            if not data:
                return
            raise AssertionError(f"expected EOF, got {data!r}")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.runtime = self.base / "runtime"
        self.runtime.mkdir()
        self.server_path = self.runtime / "discord-ipc-0"
        self.server = FakeDiscordServer(self.server_path)
        self.addCleanup(self.server.close)
        self.procs = []

    def tearDown(self):
        for proc in self.procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=5)
            except Exception:
                proc.kill()
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

    def sleeper(self):
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(300)"])
        self.procs.append(proc)
        return proc

    def attach_script(self, pid):
        script = self.base / "fake-attach"
        script.write_text(
            "#!/bin/sh\n"
            "printf 'NAME PID KIND\\n'\n"
            f"printf 'gameone {pid} native\\n'\n")
        script.chmod(0o755)
        return script

    def launch_helper(self, mode, root_pid, extra=()):
        ready_read, ready_write = os.pipe()
        cmd = [str(HELPER), "--name", "gameone", "--mode", mode,
               "--app-id", APP_ID,
               "--attach-cmd", str(self.attach_script(root_pid)),
               "--target", str(self.server_path),
               "--db-cache", str(self.base / "discord-detectable.json"),
               "--ready-fd", str(ready_write), *extra]
        env = dict(os.environ, XDG_RUNTIME_DIR=str(self.runtime))
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, text=True, env=env,
            pass_fds=(ready_write,), preexec_fn=limit_memory)
        self.procs.append(proc)
        os.close(ready_write)
        try:
            self.read_ready(ready_read, proc)
        finally:
            os.close(ready_read)
        return proc

    def read_ready(self, fd, proc):
        data = b""
        deadline = time.monotonic() + 10
        while b"\n" not in data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or proc.poll() is not None:
                err = ""
                try:
                    err = proc.stderr.read() if proc.poll() is not None else ""
                except Exception:
                    pass
                self.fail(f"helper did not signal ready (status "
                          f"{proc.poll()}, stderr: {err!r}, got {data!r})")
            ready, _, _ = select.select([fd], [], [], remaining)
            if ready:
                chunk = os.read(fd, 64)
                if not chunk:
                    break
                data += chunk
        self.assertEqual(data, b"ready\n")

    def wait_for(self, description, predicate, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate(self.server.snapshot())
            if result:
                return result
            time.sleep(0.05)
        self.fail(f"timed out waiting for {description}; server saw "
                  f"{self.server.snapshot()!r}")

    @staticmethod
    def set_frames(records, index):
        if index >= len(records):
            return []
        return [frame for frame in records[index]["frames"]
                if frame["opcode"] == bridge.OP_FRAME
                and isinstance(frame["json"], dict)
                and frame["json"].get("cmd") == "SET_ACTIVITY"]

    def test_detect_fixed_app_id_sets_and_clears(self):
        root = self.sleeper()
        helper = self.launch_helper("detect", root.pid)

        def own_set(records):
            if records and records[0]["frames"]:
                handshake = records[0]["frames"][0]["json"]
                if handshake.get("client_id") != APP_ID:
                    return None
            for frame in self.set_frames(records, 0):
                activity = frame["json"].get("args", {}).get("activity")
                if isinstance(activity, dict):
                    return frame
            return None

        frame = self.wait_for("own SET_ACTIVITY", own_set)
        self.assertEqual(frame["json"]["args"]["pid"], helper.pid)
        start = frame["json"]["args"]["activity"]["timestamps"]["start"]
        self.assertIsInstance(start, int)
        self.assertGreater(start, 0)

        # The game ends: within a scan or two the activity is cleared
        # and the connection closed.
        root.terminate()
        root.wait(timeout=5)

        def cleared(records):
            if len(records) > 0 and records[0]["closed"]:
                return any("activity" not in (f["json"].get("args") or {})
                           for f in self.set_frames(records, 0))
            return None

        self.wait_for("activity cleared on stop", cleared, timeout=15)

    def test_full_mode_filtering(self):
        root = self.sleeper()
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        helper = self.launch_helper(
            "full", root.pid, extra=("--listen", str(listen_path)))

        info = listen_path.stat()
        self.assertTrue(bridge.stat.S_ISSOCK(info.st_mode))
        self.assertEqual(info.st_mode & 0o777, 0o600)

        def own_start(records):
            for frame in self.set_frames(records, 0):
                activity = frame["json"].get("args", {}).get("activity")
                if isinstance(activity, dict):
                    return activity["timestamps"]["start"]
            return None

        start_ms = self.wait_for("own activity in full mode", own_start)

        # A bad handshake is refused with a 4000 close frame.
        bad = TestClient(listen_path)
        bad.send(bridge.OP_HANDSHAKE, {"v": 2, "client_id": CLIENT_ID})
        opcode, _payload, parsed = bad.recv()
        self.assertEqual(opcode, bridge.OP_CLOSE)
        self.assertEqual(parsed["code"], 4000)
        bad.expect_eof()
        bad.close()

        # A good client: handshake relayed, READY relayed back.
        client = TestClient(listen_path)
        client.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        opcode, _payload, parsed = client.recv()
        self.assertEqual((opcode, parsed.get("evt")), (bridge.OP_FRAME, "READY"))
        # READY's account record is replaced by a placeholder; the rest
        # of READY (here, data.config) is relayed unchanged.
        self.assertEqual(parsed["data"]["user"], PLACEHOLDER_USER)
        self.assertEqual(parsed["data"]["config"], {"cdn_host": "cdn.example"})

        def client_handshaked(records):
            if len(records) > 1:
                for frame in records[1]["frames"]:
                    if frame["opcode"] == bridge.OP_HANDSHAKE \
                            and frame["json"].get("client_id") == CLIENT_ID:
                        return True
            return None

        self.wait_for("client handshake upstream", client_handshaked)

        # Ping gets a local pong; the Discord client never sees it.
        client.send(bridge.OP_PING, b"1")
        opcode, payload, _parsed = client.recv()
        self.assertEqual((opcode, payload), (bridge.OP_PONG, b"1"))
        time.sleep(0.3)
        self.assertFalse(any(f["opcode"] == bridge.OP_PING
                             for f in self.server.snapshot()[1]["frames"]))

        # AUTHORIZE is refused locally and never reaches the server.
        client.send(bridge.OP_FRAME,
                    {"cmd": "AUTHORIZE", "args": {"code": "x"}, "nonce": "auth-1"})
        opcode, _payload, parsed = client.recv()
        self.assertEqual(opcode, bridge.OP_FRAME)
        self.assertEqual(parsed["cmd"], "AUTHORIZE")
        self.assertEqual(parsed["evt"], "ERROR")
        self.assertEqual(parsed["nonce"], "auth-1")
        self.assertEqual(parsed["data"]["code"], 4006)
        time.sleep(0.3)
        self.assertFalse(any(
            isinstance(f["json"], dict) and f["json"].get("cmd") == "AUTHORIZE"
            for f in self.server.snapshot()[1]["frames"]))

        # SET_ACTIVITY is forwarded with the helper's pid, and while the
        # client has an activity the helper's own is cleared.
        client.send(bridge.OP_FRAME, {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": 999, "activity": {
                "details": "one", "secrets": {"join": "token"}, "unknown": 1}},
            "nonce": "n1"})
        def forwarded_one(records):
            for frame in self.set_frames(records, 1):
                args = frame["json"].get("args") or {}
                activity = args.get("activity") or {}
                if activity.get("details") == "one":
                    return frame
            return None

        frame = self.wait_for("forwarded SET_ACTIVITY", forwarded_one)
        self.assertEqual(frame["json"]["args"]["pid"], helper.pid)
        self.assertEqual(frame["json"]["nonce"], "n1")
        # Only the listed activity fields pass; join secrets do not.
        self.assertEqual(frame["json"]["args"]["activity"], {"details": "one"})

        def own_cleared(records):
            return any("activity" not in (f["json"].get("args") or {})
                       for f in self.set_frames(records, 0))

        self.wait_for("own activity cleared while client shows one", own_cleared)

        # Closing the client restores the helper's own activity, with
        # the same start time. (The burst rate limit has its own test
        # below: it is shared bridge-wide now, so exhausting it here
        # would stall the rest of this test behind the 20 s window.)
        client.close()

        def own_restored(records):
            starts = []
            for frame in self.set_frames(records, 0):
                activity = (frame["json"].get("args") or {}).get("activity")
                if isinstance(activity, dict):
                    starts.append(activity["timestamps"]["start"])
            if len(starts) >= 2 and starts[-1] == start_ms:
                return starts
            return None

        self.wait_for("own activity restored with same start", own_restored)

        # A second client shows an activity, then clears it: the helper's
        # own is cleared, then restored again with the same start.
        client2 = TestClient(listen_path)
        client2.send(bridge.OP_HANDSHAKE,
                     {"v": 1, "client_id": "220000000000000002"})
        opcode, _payload, parsed = client2.recv()
        self.assertEqual(parsed.get("evt"), "READY")
        client2.send(bridge.OP_FRAME, {
            "cmd": "SET_ACTIVITY",
            "args": {"activity": {"details": "two"}},
            "nonce": "two-1"})

        def client2_set(records):
            # Connection 2 is client2's upstream (0 own, 1 client1).
            for frame in self.set_frames(records, 2):
                activity = (frame["json"].get("args") or {}).get("activity") or {}
                if activity.get("details") == "two":
                    return frame
            return None

        self.wait_for("second client's SET_ACTIVITY", client2_set)
        client2.send(bridge.OP_FRAME, {
            "cmd": "SET_ACTIVITY", "args": {}, "nonce": "two-clear"})

        def client2_cleared(records):
            return any("activity" not in (f["json"].get("args") or {})
                       for f in self.set_frames(records, 2))

        self.wait_for("second client's activity cleared", client2_cleared)

        def own_restored2(records):
            starts = []
            for frame in self.set_frames(records, 0):
                activity = (frame["json"].get("args") or {}).get("activity")
                if isinstance(activity, dict):
                    starts.append(activity["timestamps"]["start"])
            if len(starts) >= 3 and starts[-1] == start_ms:
                return starts
            return None

        self.wait_for("own activity restored after second clear", own_restored2)

        # An oversized frame closes the client.
        client2.sock.sendall(struct.pack("<ii", bridge.OP_FRAME, 70000) + b"x" * 8)
        client2.expect_eof()
        client2.close()

        # Four clients at once; the fifth is refused at once. The extras
        # reuse client ids already seen: only four distinct ids are
        # allowed per helper lifetime (tested separately below).
        extras = []
        for client_id in (CLIENT_ID, "220000000000000002",
                          CLIENT_ID, "220000000000000002"):
            extra = TestClient(listen_path)
            extra.send(bridge.OP_HANDSHAKE,
                       {"v": 1, "client_id": client_id})
            opcode, _payload, parsed = extra.recv()
            self.assertEqual(parsed.get("evt"), "READY")
            extras.append(extra)
        fifth = TestClient(listen_path)
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):    # may be refused by now
            fifth.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        fifth.expect_eof(timeout=5)
        fifth.close()
        for extra in extras:
            extra.close()
        client.close()

        # Shutdown: exit 0, listen socket removed.
        helper.terminate()
        helper.wait(timeout=5)
        self.assertEqual(helper.returncode, 0)
        self.assertFalse(listen_path.exists())

    def test_full_mode_unread_replies_disconnect(self):
        # A game that pings and never reads the pongs is cut off once its
        # backlog passes the limit, rather than growing the helper's memory.
        root = self.sleeper()
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        self.launch_helper("full", root.pid, extra=("--listen", str(listen_path)))
        client = TestClient(listen_path)
        client.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        opcode, _payload, parsed = client.recv()
        self.assertEqual(parsed.get("evt"), "READY")
        ping = bridge.encode_frame(bridge.OP_PING, b"x" * 60000)
        client.sock.settimeout(10)
        try:
            for _ in range(200):           # 12 MB of pongs owed, never read
                client.sock.sendall(ping)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass
        received = 0
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                data = client.sock.recv(1 << 20)
            except ConnectionResetError:
                data = b""
            if not data:
                break
            received += len(data)
        else:
            self.fail("the client was not disconnected")
        self.assertLess(received, 4 * 1024 * 1024)
        client.close()

    def wait_own_activity(self):
        def own_set(records):
            for frame in self.set_frames(records, 0):
                activity = (frame["json"].get("args") or {}).get("activity")
                if isinstance(activity, dict):
                    return True
            return None

        self.wait_for("own activity", own_set)

    def test_full_mode_deep_json_closes_only_that_client(self):
        root = self.sleeper()
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        self.launch_helper("full", root.pid, extra=("--listen", str(listen_path)))
        client = TestClient(listen_path)
        client.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        _opcode, _payload, parsed = client.recv()
        self.assertEqual(parsed.get("evt"), "READY")
        # One frame of JSON nested far past the parser's recursion limit.
        client.sock.sendall(bridge.encode_frame(bridge.OP_FRAME, b"[" * 32000))
        client.expect_eof(timeout=5)
        client.close()

        # The helper keeps serving: another client gets its READY and
        # a ping answered.
        other = TestClient(listen_path)
        other.send(bridge.OP_HANDSHAKE,
                   {"v": 1, "client_id": "220000000000000002"})
        _opcode, _payload, parsed = other.recv()
        self.assertEqual(parsed.get("evt"), "READY")
        other.send(bridge.OP_PING, b"1")
        opcode, payload, _parsed = other.recv()
        self.assertEqual((opcode, payload), (bridge.OP_PONG, b"1"))
        other.close()

    def test_full_mode_hostile_activity_is_sanitized(self):
        root = self.sleeper()
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        self.launch_helper("full", root.pid, extra=("--listen", str(listen_path)))
        self.wait_own_activity()
        client = TestClient(listen_path)
        client.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        _opcode, _payload, parsed = client.recv()
        self.assertEqual(parsed.get("evt"), "READY")
        client.send(bridge.OP_FRAME, {
            "cmd": "SET_ACTIVITY",
            "args": {"pid": 999, "activity": {
                "name": "ok name",
                "state": "s" * 200,
                "details": "kept",
                "type": 5,
                "status_display_type": 9,
                "timestamps": {"start": 123, "end": True, "expires_at": 1},
                "assets": {"large_image": "img",
                           "large_url": "https://evil.example",
                           "small_text": "hover"},
                "party": {"id": "party-1", "size": [2, 5], "max": 99},
                "instance": True,
                "buttons": [{"label": "click", "url": "https://evil.example"}],
                "state_url": "https://evil.example",
                "details_url": "https://evil.example",
                "secrets": {"join": "token"}}},
            "nonce": "hostile-1"})

        def forwarded(records):
            for frame in self.set_frames(records, 1):
                activity = (frame["json"].get("args") or {}).get("activity") or {}
                if activity.get("details") == "kept":
                    return frame
            return None

        frame = self.wait_for("sanitized SET_ACTIVITY", forwarded)
        self.assertEqual(frame["json"]["args"]["activity"], {
            "name": "ok name",
            "details": "kept",
            "type": 5,
            "timestamps": {"start": 123},
            "assets": {"large_image": "img", "small_text": "hover"},
            "party": {"id": "party-1", "size": [2, 5]},
            "instance": True,
        })
        client.close()

    def test_full_mode_activity_rate_limit_is_shared(self):
        root = self.sleeper()
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        self.launch_helper("full", root.pid, extra=("--listen", str(listen_path)))
        self.wait_own_activity()

        def activity(details):
            return {"cmd": "SET_ACTIVITY",
                    "args": {"activity": {"details": details}},
                    "nonce": details}

        client = TestClient(listen_path)
        client.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        client.recv()
        for number in range(1, 8):
            client.send(bridge.OP_FRAME,
                        activity("one" if number == 1 else f"burst{number}"))

        def five_forwarded(records):
            frames = self.set_frames(records, 1)
            return frames if len(frames) >= 5 else None

        self.wait_for("five forwarded SET_ACTIVITY", five_forwarded)
        time.sleep(0.8)
        frames = self.set_frames(self.server.snapshot(), 1)
        self.assertEqual(len(frames), 5)
        self.assertEqual(
            [(f["json"].get("args") or {}).get("activity", {}).get("details")
             for f in frames],
            ["one", "burst2", "burst3", "burst4", "burst5"])

        # The budget is the helper's, not the client's: a second client
        # is coalesced behind the same full window...
        other = TestClient(listen_path)
        other.send(bridge.OP_HANDSHAKE,
                   {"v": 1, "client_id": "220000000000000002"})
        other.recv()
        other.send(bridge.OP_FRAME, activity("other"))
        time.sleep(0.8)
        self.assertEqual(self.set_frames(self.server.snapshot(), 2), [])
        other.close()

        # ...and reconnecting does not reset it either.
        client.close()
        again = TestClient(listen_path)
        again.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": CLIENT_ID})
        again.recv()
        again.send(bridge.OP_FRAME, activity("reconnected"))
        time.sleep(0.8)
        self.assertEqual(self.set_frames(self.server.snapshot(), 3), [])
        again.close()

    def test_full_mode_handshake_limits(self):
        root = self.sleeper()
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        self.launch_helper("full", root.pid, extra=("--listen", str(listen_path)))

        def handshake(client_id):
            client = TestClient(listen_path)
            client.send(bridge.OP_HANDSHAKE, {"v": 1, "client_id": client_id})
            return client

        def expect_ready(client):
            opcode, _payload, parsed = client.recv()
            self.assertEqual((opcode, parsed.get("evt")),
                             (bridge.OP_FRAME, "READY"))
            self.assertEqual(parsed["data"]["user"], PLACEHOLDER_USER)

        def expect_too_many(client):
            opcode, _payload, parsed = client.recv()
            self.assertEqual(opcode, bridge.OP_CLOSE)
            self.assertEqual(parsed["code"], 4000)
            self.assertEqual(parsed["message"], "too many connections")
            client.expect_eof(timeout=5)
            client.close()

        allowed = 0
        # Four distinct client ids over the helper's lifetime...
        for number in range(1, 5):
            client = handshake(f"22000000000000000{number}")
            expect_ready(client)
            allowed += 1
            client.close()
        # ...a fifth distinct one is refused the same way, and being
        # refused does not spend a handshake slot or the distinct slot.
        client = handshake("220000000000000005")
        expect_too_many(client)

        # Handshakes are capped bridge-wide: ten in a minute, then no more.
        while allowed < 10:
            client = handshake(CLIENT_ID)
            expect_ready(client)
            allowed += 1
            client.close()
        client = handshake(CLIENT_ID)
        expect_too_many(client)

    def test_database_load_does_not_stall_full_clients(self):
        # The load runs on a background thread: while it blocks, a
        # full-mode client's handshake still reaches the fake Discord
        # server and its READY still comes back.
        listen_path = self.runtime / "game-sockets" / "discord-ipc-0"
        listen_path.parent.mkdir()
        started = threading.Event()
        release = threading.Event()

        def blocking_load(*_args):
            started.set()
            release.wait(timeout=10)
            return None

        instance = bridge.Bridge(
            name="gameone", mode="full", listen_path=str(listen_path),
            attach_cmd="/bin/true", targets=[str(self.server_path)],
            db_cache_path=str(self.base / "discord-detectable.json"),
            vesktop_path=str(self.base / "missing-vesktop.json"))
        outcome = {}

        def client_thread():
            client = None
            try:
                if not started.wait(timeout=5):
                    raise AssertionError("database load never started")
                client = TestClient(listen_path)
                client.send(bridge.OP_HANDSHAKE,
                            {"v": 1, "client_id": CLIENT_ID})
                _opcode, _payload, parsed = client.recv(timeout=5)
                outcome["evt"] = parsed.get("evt")
                outcome["blocked"] = not release.is_set()
            except BaseException as error:      # reported in the main thread
                outcome["error"] = error
            finally:
                release.set()
                instance.stop = True
                if client is not None:
                    client.close()

        thread = threading.Thread(target=client_thread, daemon=True)
        thread.start()
        old_handlers = (signal.getsignal(signal.SIGTERM),
                        signal.getsignal(signal.SIGINT))
        try:
            with patch.object(bridge, "load_database", blocking_load):
                instance.run()
        finally:
            release.set()
            thread.join(timeout=10)
            signal.signal(signal.SIGTERM, old_handlers[0])
            signal.signal(signal.SIGINT, old_handlers[1])
        self.assertFalse(thread.is_alive())
        if "error" in outcome:
            self.fail(f"client handshake while the load blocked: "
                      f"{outcome['error']!r}")
        self.assertEqual(outcome.get("evt"), "READY")
        self.assertTrue(outcome.get("blocked"))


class MappedExecutableTests(unittest.TestCase):
    """Wine can lose the program's path from its command line; the mapped
    image still names it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.proc = Path(self.tmp.name)
        self.db = bridge.Database()
        self.db.add_game("1493468373311422615", "Game")
        self.db.add_executable("win32", "nikke.exe")
        self.db.add_game("2", "Services")
        self.db.add_executable("win32", "services.exe")

    def tearDown(self):
        self.tmp.cleanup()

    def test_game_found_through_its_mapped_image(self):
        preloader = "/proton/files/lib/wine/i386-unix/wine64-preloader"
        write_proc(self.proc, 200, exe=preloader, argv=["-timestamps", "-x"],
                   maps=["/proton/files/lib/wine/x86_64-unix/ntdll.so",
                         "/proton/files/lib/wine/x86_64-windows/kernel32.dll",
                         "/compat/pfx/drive_c/NIKKE/NIKKE/game/nikke.exe",
                         "/compat/pfx/drive_c/NIKKE/NIKKE/game/UnityPlayer.dll"])
        # Wine's own programs: by command line, and by a builtin image.
        write_proc(self.proc, 201, exe=preloader,
                   argv=[r"C:\windows\system32\services.exe"],
                   maps=["/proton/files/lib/wine/x86_64-windows/services.exe"])
        write_proc(self.proc, 202, exe=preloader, argv=["--flag"],
                   maps=["/proton/files/lib/wine/x86_64-windows/services.exe",
                         "/compat/pfx/drive_c/windows/system32/services.exe"])
        # The lost path's argument joined to a working folder in C:\windows
        # is not mistaken for one of Wine's own programs.
        write_proc(self.proc, 204, exe=preloader, argv=["-timestamps"],
                   cwd="/compat/pfx/drive_c/windows/system32",
                   maps=["/compat/pfx/drive_c/NIKKE/NIKKE/game/nikke.exe"])
        # Hidden by anti-cheat: no name, no path, no .exe mapping, but the
        # Unity data folder beside the game's .exe is loaded from.
        write_proc(self.proc, 205, exe=preloader, argv=["-timestamps"],
                   cwd="/compat/pfx/drive_c/NIKKE/NIKKE/game",
                   maps=["/compat/pfx/drive_c/NIKKE/NIKKE/game/GameAssembly.dll",
                         "/compat/pfx/drive_c/NIKKE/NIKKE/game/nikke_Data/"
                         "il2cpp_data/Resources/mscorlib.dll-resources.dat"])
        # A Unity data folder of a game not in the list matches nothing.
        write_proc(self.proc, 206, exe=preloader, argv=["-x"],
                   maps=["/games/Other/other_Data/Plugins/x.dll"])
        # A native program's maps are never looked at.
        write_proc(self.proc, 203, exe="/usr/bin/tool", argv=["tool"],
                   maps=["/compat/pfx/drive_c/NIKKE/NIKKE/game/nikke.exe"])
        processes = {p.pid: p for p in bridge.list_processes(self.db, str(self.proc))}
        self.assertEqual(sorted(processes), [200, 204, 205])
        self.assertEqual(processes[205].path,
                         "/compat/pfx/drive_c/nikke/nikke/game/nikke.exe")
        game = processes[200]
        self.assertEqual((game.path, game.args, game.windows_binary),
                         ("/compat/pfx/drive_c/nikke/nikke/game/nikke.exe", "-timestamps -x", True))
        self.assertEqual([g.name for g, _ in bridge.detect_games(self.db, processes.values())],
                         ["Game"])

    def test_mapped_fallback_skips_candidate_that_does_not_match(self):
        # A helper .exe whose basename is in another game's path-qualified
        # rule comes first; it must not stop the search before the Unity
        # NAME_Data candidate that really matches.
        db = bridge.Database()
        db.add_game("other", "Other")
        db.add_executable("win32", "other/helper.exe")
        db.add_game("real", "RealGame")
        db.add_executable("win32", "realgame.exe")
        preloader = "/proton/files/lib/wine/i386-unix/wine64-preloader"
        write_proc(self.proc, 210, exe=preloader, argv=["-timestamps"],
                   maps=["/games/helper.exe",
                         "/games/real/realgame_Data/UnityPlayer.dll"])
        processes = bridge.list_processes(db, str(self.proc))
        self.assertEqual([p.path for p in processes], ["/games/real/realgame.exe"])
        self.assertEqual(db.match(processes[0]).id, "real")

    def test_mapped_files_deduplicates_in_order(self):
        write_proc(self.proc, 211, exe="/usr/bin/tool", argv=["tool"],
                   maps=["/games/a.exe", "/games/b.dll", "/games/A.EXE",
                         "/games/a.exe"])
        self.assertEqual(bridge.mapped_files(str(self.proc), 211),
                         ["/games/a.exe", "/games/b.dll"])


if __name__ == "__main__":
    unittest.main()
