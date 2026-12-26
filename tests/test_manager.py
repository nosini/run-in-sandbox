"""Manager storage and launch contracts; GTK integration runs on a display."""
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
loader = importlib.machinery.SourceFileLoader("manager_core", str(repo_path("sandbox-manager-lib.py")))
spec = importlib.util.spec_from_loader(loader.name, loader)
core = importlib.util.module_from_spec(spec)
loader.exec_module(core)

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_evb_unpack import evb_exe, folder as evb_folder, stored as evb_stored  # noqa: E402


def png_chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def icon_png(red=0):
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + png_chunk(b"IDAT", zlib.compress(bytes((0, red, 0, 255)))) + png_chunk(b"IEND", b""))


PNG = icon_png()


def godot_pack(version="4.3.0"):
    """An empty Godot 4.x pack (format 2), enough for detection."""
    major, minor, patch = (int(part) for part in version.split("."))
    return (struct.pack("<4sIIII", b"GDPC", 2, major, minor, patch)
            + struct.pack("<IQ", 0, 0) + b"\0" * 64 + struct.pack("<I", 0))


def elf(machine=None, entry=0x401000, kind=2):
    """A 64-bit ELF header: an executable for this machine by default."""
    machine = machine or core.Library.ELF_MACHINES[os.uname().machine]
    return (b"\x7fELF" + bytes([2, 1, 1]) + bytes(9)
            + struct.pack("<HHIQ", kind, machine, 1, entry) + bytes(32))


def elf32(machine=None, entry=0x8048000, kind=2):
    """A 32-bit ELF header: this machine's 32-bit form by default."""
    host = core.Library.ELF_MACHINES[os.uname().machine]
    machine = machine or (3 if host == 62 else host)
    return (b"\x7fELF" + bytes([1, 1, 1]) + bytes(9)
            + struct.pack("<HHIIIIIHHHHHH", kind, machine, 1, entry, 0, 0, 0, 52, 0, 0, 0, 0, 0))


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        # Shortcuts too go to the test's own folder, never the real one.
        self.library = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"),
                                    home=self.home, config=self.home / "config",
                                    data=self.home / "data")

    def test_new_install_and_game_use_the_same_persistent_prefix(self):
        entry = self.library.create("NIKKE", "/runners/DWProton", internet=True)
        installer = self.home / "downloads" / "setup with spaces.exe"
        installer.parent.mkdir()
        installer.write_text("installer")
        install, env = self.library.command(entry, installer=installer)
        self.assertIsNone(env)
        self.assertIn("--proton=/runners/DWProton", install)
        self.assertIn("--net", install)
        self.assertEqual(install[-2:], [entry["directory"], "/installer/setup with spaces.exe"])
        prefix = self.library.capture(entry["name"]) / "compat/pfx/drive_c/NIKKE"
        prefix.mkdir(parents=True)
        game = prefix / "nikke_launcher.exe"
        game.write_text("game")
        entry["program"] = "/compat/pfx/drive_c/NIKKE/nikke_launcher.exe"
        entry["arguments"] = '--region "some region"'
        play, _ = self.library.command(entry)
        self.assertEqual(play[-3:], [entry["program"], "--region", "some region"])
        self.assertEqual(install[install.index("--name") + 1], play[play.index("--name") + 1])
        self.assertEqual(self.library.programs(entry), [(entry["program"], "C:\\NIKKE\\nikke_launcher.exe")])

    def test_msi_install_has_separate_argv_and_does_not_execute_shell_text(self):
        entry = self.library.create("$(touch bad) game")
        installer = self.home / "a; touch bad.msi"
        installer.touch()
        command, _ = self.library.command(entry, installer=installer)
        self.assertEqual(command[-3:], ["msiexec.exe", "/i", "/installer/a; touch bad.msi"])
        self.assertFalse((self.home / "bad").exists())

    def test_wine_tools_are_named_so_proton_waits_for_them(self):
        # Proton's steam.exe waits only for a command ending in .exe; without
        # it the sandbox closed under winecfg as soon as it was started.
        entry = self.library.create("Tools game")
        for tool, expected in (("winecfg", ["winecfg.exe"]), ("regedit", ["regedit.exe"]),
                               ("cmd", ["wineconsole.exe", "cmd.exe"])):
            command, _ = self.library.command(entry, tool=tool)
            self.assertEqual(command[command.index("--") + 2:], expected)

    def test_existing_captures_are_discovered_without_fabricating_a_launcher(self):
        capture = self.library.root / "old-game"
        capture.mkdir(parents=True)
        entry, = self.library.entries()
        self.assertEqual(entry["name"], "old-game")
        self.assertEqual(entry["selection"], "")
        core.atomic_write(capture / "source.json", json.dumps({"directory": "/games/old"}))
        self.assertEqual(self.library.entries()[0]["selection"], "/games/old")

    def test_installation_filters_use_location_instead_of_runtime(self):
        internal = self.library.create("Internal game")
        external = {**internal, "name": "external", "title": "External game",
                    "directory": str(self.home / "games"), "kind": "existing"}
        self.assertTrue(self.library.matches(internal, "GAME", "sandbox"))
        self.assertFalse(self.library.matches(internal, "", "external"))
        self.assertTrue(self.library.matches(external, "external", "external"))
        self.assertFalse(self.library.matches(external, "internal", "all"))
        self.assertEqual(self.library.installation({**internal, "kind": "existing"}), "sandbox")
        unknown = {**external, "directory": ""}
        self.assertTrue(self.library.matches(unknown))
        self.assertFalse(self.library.matches(unknown, "", "external"))
        # A location found beforehand is used as it is.
        self.assertTrue(self.library.matches(external, "", "sandbox", "sandbox"))

    def test_runtime_names_what_play_starts_and_search_finds_it(self):
        windows = self.library.create("Windows game")
        self.assertEqual(self.library.runtime(windows), "Windows program · Proton")
        game = self.native_game(self.home / "Games/Ace")
        entry = dict(name="ace", title="Ace", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="mkxp")
        self.library.capture("ace").mkdir(parents=True)
        self.library.save_entry(entry)
        runtime = self.library.runtime(entry)
        self.assertEqual(runtime, "RPG Maker XP/VX/VX Ace · mkxp-z")
        self.assertTrue(self.library.matches(entry, "vx ace", runtime=runtime))
        self.assertTrue(self.library.matches(entry, "MKXP", runtime=runtime))
        self.assertFalse(self.library.matches(entry, "nw.js", runtime=runtime))
        self.assertFalse(self.library.matches(entry, "mkxp"))  # no runtime known
        # Launch with Proton in the settings decides it, as for Play.
        self.library.save_preferences("ace", {"scope": "game", "launch_with": "proton"})
        self.assertEqual(self.library.runtime(entry), "Windows program · Proton")

    def test_programs_follow_launch_with_through_the_proton_runtime(self):
        game = self.native_game(self.home / "Games/Ace")
        entry = dict(name="ace", title="Ace", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="mkxp")
        self.library.capture("ace").mkdir(parents=True)
        self.library.save_entry(entry)
        for label in ("Windows program · Proton", "Ren'Py · Windows build · Proton",
                      "Godot · Windows build · Proton"):
            with self.subTest(label=label):
                self.assertTrue(self.library.proton_runtime(label))
        self.assertFalse(self.library.proton_runtime(self.library.runtime(entry)))
        # Launch with Proton in the settings chooses it, with no engine change.
        self.library.save_preferences("ace", {"scope": "game", "launch_with": "proton"})
        self.assertTrue(self.library.proton_runtime(self.library.runtime(entry)))
        self.library.save_preferences("ace", {"scope": "game", "launch_with": "auto"})
        self.assertFalse(self.library.proton_runtime(self.library.runtime(entry)))

    def test_runtime_names_renpy_games_started_by_their_sh(self):
        game = self.native_game(self.home / "Games/Novel")
        entry = dict(name="novel", title="Novel", kind="existing", directory=str(game),
                     selection=str(game / "play.sh"), program="", arguments="", engine="native")
        self.library.capture("novel").mkdir(parents=True)
        self.library.save_entry(entry)
        self.assertEqual(self.library.runtime(entry), "Linux program")
        (game / "renpy").mkdir()
        self.assertEqual(self.library.runtime(entry), "Linux program")  # no game/ yet
        (game / "game").mkdir()
        runtime = self.library.runtime(entry)
        self.assertEqual(runtime, "Ren'Py · Linux build")
        self.assertTrue(self.library.matches(entry, "renpy", runtime=runtime))
        self.assertTrue(self.library.matches(entry, "Ren'Py", runtime=runtime))
        self.assertFalse(self.library.matches(entry, "renpy", runtime="Linux program"))
        # Launch with Proton still decides it.
        self.library.save_preferences("novel", {"scope": "game", "launch_with": "proton"})
        self.assertEqual(self.library.runtime(entry), "Windows program · Proton")

    def test_windows_only_renpy_follows_whether_its_sdk_is_there(self):
        # No Linux runtime and no .sh: native once the SDK of its version is
        # unpacked, Proton until then, so detected afresh each time.
        game = self.home / "Games/Novel"
        for folder in ("renpy", "game", "lib/py3-windows-x86_64"):
            (game / folder).mkdir(parents=True)
        (game / "Novel.exe").write_bytes(b"MZ")
        entry = dict(name="novel", title="Novel", kind="existing", directory=str(game),
                     selection=str(game / "Novel.exe"), program="", arguments="", engine="proton")
        self.library.capture("novel").mkdir(parents=True)
        self.library.save_entry(entry)
        with patch.object(self.library, "describe", return_value={"engine": "native"}):
            runtime = self.library.runtime(entry)
        self.assertEqual(runtime, "Ren'Py · Linux runtime from its SDK")
        self.assertTrue(self.library.matches(entry, "renpy", runtime=runtime))
        self.assertEqual(self.library.entry("novel")["engine"], "native")
        with patch.object(self.library, "describe", return_value={"engine": "proton"}):
            self.assertEqual(self.library.runtime(self.library.entry("novel")),
                             "Ren'Py · Windows build · Proton")
        self.assertEqual(self.library.entry("novel")["engine"], "proton")
        # A release with its own Linux runtime is not looked at again.
        (game / f"lib/py3-linux-{os.uname().machine}").mkdir()
        native = dict(entry, engine="native")
        with patch.object(self.library, "describe", side_effect=AssertionError("Already detected")):
            self.assertEqual(self.library.runtime(native), "Ren'Py · Linux build")

    def test_kirikiri_game_follows_whether_krkrsdl3_is_there(self):
        game = self.home / "Games/Visual"
        game.mkdir(parents=True)
        (game / "Visual.exe").write_bytes(b"MZ")
        (game / "data.xp3").write_bytes(b"XP3")
        entry = dict(name="visual", title="Visual", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="proton")
        self.library.capture("visual").mkdir(parents=True)
        self.library.save_entry(entry)
        with patch.object(self.library, "describe", return_value={"engine": "kiri"}):
            runtime = self.library.runtime(entry)
        self.assertEqual(runtime, "KiriKiri · krkrsdl3")
        self.assertEqual(self.library.entry("visual")["engine"], "kiri")
        # Removed again: Proton, detected afresh rather than remembered.
        with patch.object(self.library, "describe", return_value={"engine": "proton"}):
            self.assertEqual(self.library.runtime(self.library.entry("visual")),
                             "Windows program · Proton")
        # An .xp3 a folder down is no KiriKiri game: not looked at again.
        (game / "data.xp3").rename(game / "extra.bin")
        (game / "Extras").mkdir()
        (game / "Extras" / "data.xp3").write_bytes(b"XP3")
        with patch.object(self.library, "describe", side_effect=AssertionError("Already detected")):
            self.assertEqual(self.library.runtime(self.library.entry("visual")),
                             "Windows program · Proton")

    def test_kirikiri_game_one_folder_down_is_one(self):
        top = self.home / "Games/Nested"
        (top / "game").mkdir(parents=True)
        (top / "game" / "data.xp3").write_bytes(b"XP3")
        (top / "LELauncher.exe").write_bytes(b"MZ")
        (top / "game" / "Visual.exe").write_bytes(b"MZ")
        self.assertTrue(self.library.is_kirikiri(top))
        # Its icon is the game's, not Locale Emulator's.
        self.library.capture("nested").mkdir(parents=True)
        for selection in (top, top / "LELauncher.exe"):
            entry = dict(name="nested", title="Nested", kind="existing", directory=str(top),
                         selection=str(selection), program="", arguments="", engine="kiri")
            self.library.save_entry(entry)
            self.assertEqual(self.library.icon_sources(entry), [top / "game" / "Visual.exe"])
        (top / "Other.exe").write_bytes(b"MZ")
        self.assertFalse(self.library.is_kirikiri(top))
        (top / "Other.exe").unlink()
        (top / "second").mkdir()
        (top / "second" / "startup.tjs").write_text("// start\r\n")
        self.assertFalse(self.library.is_kirikiri(top))

    def test_kirikiri_game_without_an_exe_loses_its_label_with_krkrsdl3(self):
        game = self.home / "Games/Loose"
        game.mkdir(parents=True)
        (game / "startup.tjs").write_text("// start\r\n")
        entry = dict(name="loose", title="Loose", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="kiri")
        self.library.capture("loose").mkdir(parents=True)
        self.library.save_entry(entry)
        with patch.object(self.library, "describe", return_value={"engine": ""}):
            self.assertEqual(self.library.runtime(self.library.entry("loose")), "")
        self.assertEqual(self.library.entry("loose")["engine"], "")

    def fake_runtime_tool(self):
        """A Library whose sandbox-get-runtime answers from a script here."""
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        tool = bin_dir / "sandbox-get-runtime"
        tool.write_text(r"""#!/bin/bash
printf '%s|%s\n' "$XDG_DATA_HOME" "$*" >> "$HOME/calls"
case "$1" in
--list) printf 'godot\t4.3.0\tstable\ttemplate\t/x/godot-4.3-stable-runtime\t1\n'
        printf 'renpy\t8.3.7.1\tsdk\tsdk\t/x/renpy-8.3.7-sdk\t0\n'
        echo 'not a row' ;;
--needs) case "$3" in
         */Quest) printf 'godot\t4.3\t\t\n' ;;
         */Locked) printf 'godot\t4.3\tits pack is encrypted\t\n' ;;
         */Broken) echo 'sandbox-get-runtime: sandbox-game-lib not found' >&2; exit 1 ;;
         *) exit 3 ;;
         esac ;;
--progress) [ "$3" = hang ] && echo $$ > "$HOME/pid"
            echo 'Downloading x'; echo 'progress 10 100'; echo 'progress 100 100'
            if [ "$3" = hang ]; then exec sleep 60; fi
            if [ "$3" = 9.9 ]; then echo 'sandbox-get-runtime: no Godot 9.9 here' >&2; exit 1; fi
            echo 'Installed it' ;;
--remove) [ "$3" = /x/ok ] || { echo "sandbox-get-runtime: not a runtime this can remove: $3" >&2; exit 1; } ;;
esac
""")
        tool.chmod(0o755)
        return core.Library(bin_dir / "sandbox-game", ROOT, repo_path("Sandbox game"), home=self.home,
                            config=self.home / "config", data=self.home / "data")

    def test_engine_runtimes_come_from_sandbox_get_runtime(self):
        library = self.fake_runtime_tool()
        self.assertEqual(library.engine_runtimes(), [
            dict(engine="godot", version="4.3.0", status="stable", kind="template",
                 folder="/x/godot-4.3-stable-runtime", removable=True),
            dict(engine="renpy", version="8.3.7.1", status="sdk", kind="sdk",
                 folder="/x/renpy-8.3.7-sdk", removable=False)])
        # The library's own data folder is where it looks.
        self.assertIn(f"{self.home / 'data'}|--list", (self.home / "calls").read_text())
        games = self.home / "games"
        for name in ("Quest", "Locked", "Broken", "Other"):
            (games / name).mkdir(parents=True)
        need = lambda name: library.runtime_need(dict(directory=str(games / name)))
        self.assertEqual(need("Quest"), dict(engine="godot", version="4.3", reason="", installed=""))
        self.assertEqual(need("Locked")["reason"], "its pack is encrypted")
        self.assertIsNone(need("Other"))
        self.assertIsNone(need("Missing"))
        self.assertIsNone(library.runtime_need(dict(directory="")))
        with self.assertRaisesRegex(RuntimeError, "^sandbox-game-lib not found$"):
            need("Broken")

    def test_games_that_may_need_a_downloadable_runtime(self):
        library = self.library
        games = self.home / "games"
        (games / "Visual" / "data").mkdir(parents=True)
        (games / "Visual" / "data.xp3").write_bytes(b"XP3")
        (games / "Plain").mkdir()
        kiri, plain = dict(directory=str(games / "Visual")), dict(directory=str(games / "Plain"))
        for runtime in (library.RENPY_PROTON, library.GODOT_PROTON):
            self.assertTrue(library.may_need_runtime(plain, runtime))
        # A KiriKiri game under Proton: krkrsdl3 would run it.
        self.assertTrue(library.may_need_runtime(kiri, library.RUNTIMES["proton"]))
        self.assertFalse(library.may_need_runtime(plain, library.RUNTIMES["proton"]))
        self.assertFalse(library.may_need_runtime(kiri, library.RUNTIMES["kiri"]))
        self.assertFalse(library.may_need_runtime(dict(directory=""), library.RUNTIMES["proton"]))

    def test_runtime_downloads_of_one_version_share_a_key(self):
        key = core.Library.runtime_key
        self.assertEqual({key("godot", version) for version in
                          ("4.3", " 4.3.0 ", "4.3-stable", "4.3.0-stable", "4.03")}, {("godot", "4.3")})
        self.assertEqual(key("godot", "4.4.1"), key("godot", "4.4.1-stable"))
        self.assertEqual(key("godot", "4.5-rc2"), ("godot", "4.5-rc2"))
        self.assertEqual(key("godot", "4.5.0-rc2"), key("godot", "4.5-rc2"))
        self.assertNotEqual(key("godot", "4.5-rc2"), key("godot", "4.5"))
        self.assertNotEqual(key("godot", "4.3.1"), key("godot", "4.3"))
        self.assertEqual({key("renpy", version) for version in ("8.3.7", "8.3.7.24061811")},
                         {("renpy", "8.3.7")})
        self.assertEqual(key("renpy", "8.3"), ("renpy", "8.3.0"))
        self.assertEqual(key("godot", "nonsense"), ("godot", "nonsense"))
        # The same ASCII bounded digits sandbox-get-runtime accepts: a longer
        # or non-ASCII number stays as typed, and status compares in any case.
        long_version = "4." + "3" * 5000
        self.assertEqual(key("godot", long_version), ("godot", long_version))
        self.assertEqual(key("godot", "4.3-STABLE"), ("godot", "4.3"))
        self.assertEqual(key("godot", "٤.٣"), ("godot", "٤.٣"))
        self.assertEqual(key("renpy", "nonsense"), ("renpy", "nonsense"))
        # krkrsdl3 has one download, its latest release, however it is named.
        self.assertEqual({key("kirikiri", version) for version in ("-", "", "v1")}, {("kirikiri", "-")})

    def test_runtime_downloads_report_progress_and_failures(self):
        library = self.fake_runtime_tool()
        seen = []
        library.download_runtime("godot", "4.3", lambda *args: seen.append(args))
        self.assertEqual(seen, [(None, None, "Downloading x"), (10, 100, None), (100, 100, None),
                                (None, None, "Installed it")])
        with self.assertRaisesRegex(RuntimeError, "^no Godot 9.9 here$"):
            library.download_runtime("godot", "9.9")
        with self.assertRaises(ValueError):
            library.download_runtime("unity", "6")
        # krkrsdl3's latest release: no version goes to the tool.
        seen.clear()
        library.download_runtime("kirikiri", "-", lambda *args: seen.append(args))
        self.assertEqual(seen[-1], (None, None, "Installed it"))
        self.assertIn(f"{self.home / 'data'}|--progress kirikiri\n", (self.home / "calls").read_text())
        library.remove_runtime("/x/ok")
        with self.assertRaisesRegex(RuntimeError, "not a runtime this can remove"):
            library.remove_runtime("/x/other")
        # Arguments are never options to the tool.
        self.assertIn("--remove -- /x/ok", (self.home / "calls").read_text())

    def alive(self, pid):
        try:
            os.kill(pid, 0)
            # A killed process can wait as a zombie for the container's init.
            return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
        except (ProcessLookupError, FileNotFoundError, IndexError):
            return False

    def test_a_failed_download_read_ends_its_child(self):
        library = self.fake_runtime_tool()
        def broken(*_):
            raise KeyError("progress")
        started = time.monotonic()
        with self.assertRaises(KeyError):
            library.download_runtime("godot", "hang", broken)
        # Waiting for the child instead of ending it takes its full minute.
        self.assertLess(time.monotonic() - started, 30)
        self.assertFalse(self.alive(int((self.home / "pid").read_text())))
        self.assertEqual(library.download_processes, set())

    def test_stopping_downloads_ends_the_running_ones_and_refuses_new_ones(self):
        library = self.fake_runtime_tool()
        failure = []
        def download():
            try:
                library.download_runtime("godot", "hang")
            except RuntimeError as error:
                failure.append(str(error))
        thread = threading.Thread(target=download)
        thread.start()
        for _ in range(100):
            if ((self.home / "pid").is_file() and (self.home / "pid").read_text()
                    and library.download_processes):
                break
            time.sleep(0.05)
        pid = int((self.home / "pid").read_text())
        library.stop_downloads()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(self.alive(pid))
        self.assertEqual(len(failure), 1)
        with self.assertRaisesRegex(RuntimeError, "closing"):
            library.download_runtime("godot", "4.3")

    def test_stopping_downloads_signals_each_child_once_and_reaps_it(self):
        library = self.fake_runtime_tool()

        class CountedProcess:
            """A real child, counting the stop requests it is sent."""
            def __init__(self, process):
                self.process = process
                self.terminated = 0

            def poll(self):
                return self.process.poll()

            def terminate(self):
                self.terminated += 1
                self.process.terminate()

            def kill(self):
                self.process.kill()

            def wait(self, timeout=None):
                return self.process.wait(timeout)

            @property
            def returncode(self):
                return self.process.returncode

        script = r'''
import signal, sys, time
ready = sys.argv[1]
signal.signal(signal.SIGTERM, lambda signum, frame: None)
open(ready, "w").close()
while True:
    time.sleep(0.05)
'''
        children = []
        try:
            for index in range(2):
                ready = self.home / f"ready-{index}"
                process = subprocess.Popen([sys.executable, "-I", "-c", script, str(ready)])
                children.append(CountedProcess(process))
                library.download_processes.add(children[-1])
            for index in range(2):
                for _ in range(100):
                    if (self.home / f"ready-{index}").is_file():
                        break
                    time.sleep(0.02)
                self.assertTrue((self.home / f"ready-{index}").is_file())
            library.stop_downloads()
            for child in children:
                # A second SIGTERM would interrupt sandbox-get-runtime's cleanup.
                self.assertEqual(child.terminated, 1)
                # A killed child is waited for, leaving no zombie behind.
                self.assertIsNotNone(child.returncode)
                self.assertFalse(Path(f"/proc/{child.process.pid}/stat").exists())
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait()

    def test_runtime_tool_missing_is_said_plainly(self):
        library = core.Library(self.home / "nowhere/sandbox-game", ROOT, repo_path("Sandbox game"),
                               home=self.home, config=self.home / "config", data=self.home / "data")
        with self.assertRaisesRegex(ValueError, "sandbox-get-runtime is not installed"):
            library.engine_runtimes()

    def test_windows_only_godot_follows_whether_its_runtime_is_there(self):
        # A Godot Windows export is native once the official runtime of its
        # exact version is installed, and under Proton until then.
        game = self.home / "Games/Spark"
        game.mkdir(parents=True)
        (game / "Spark.exe").write_bytes(b"MZ")
        (game / "Spark.pck").write_bytes(godot_pack("4.3.0"))
        entry = dict(name="spark", title="Spark", kind="existing", directory=str(game),
                     selection=str(game / "Spark.exe"), program="", arguments="",
                     engine="proton")
        self.library.capture("spark").mkdir(parents=True)
        self.library.save_entry(entry)
        arch = os.uname().machine
        runtime_name = "linux_release.arm64" if arch in ("aarch64", "arm64") \
            else "linux_release.x86_64"
        runtime_dir = self.home / ".local/share/godot/export_templates/4.3.stable"
        environment = {"HOME": str(self.home),
                       "XDG_DATA_HOME": str(self.home / ".local" / "share")}
        with patch.dict(os.environ, environment):
            os.environ.pop("GODOT_RUNTIME", None)
            self.assertTrue(self.library.is_godot_windows_only(game))
            self.assertEqual(self.library.runtime(self.library.entry("spark")),
                             "Godot · Windows build · Proton")
            runtime_dir.mkdir(parents=True)
            (runtime_dir / "version.txt").write_text("4.3.stable\n")
            runtime = runtime_dir / runtime_name
            runtime.write_text("#!/bin/sh\n")
            runtime.chmod(0o755)
            # The entry the manager holds still says Proton, from before the
            # runtime came: Remove Windows prefix is offered all the same,
            # and the entry follows (Overview, shortcuts and Programs read it).
            (self.library.capture("spark") / "compat/pfx").mkdir(parents=True)
            held = self.library.entry("spark")
            self.assertTrue(self.library.prefix_obsolete(dict(held)))
            runtime_label = self.library.runtime(held)
            self.assertEqual(runtime_label, "Godot · Linux runtime")
            self.assertEqual(held["engine"], "native")
            self.assertFalse(self.library.uses_proton(held))
            self.assertTrue(self.library.prefix_obsolete(held, runtime_label))
            self.assertTrue(self.library.matches(entry, "godot", runtime=runtime_label))
            shutil.rmtree(runtime_dir)
            self.assertEqual(self.library.runtime(self.library.entry("spark")),
                             "Godot · Windows build · Proton")
        # A .sh or a Linux program of its own is a native Godot build, not
        # the Windows-only case this label follows.
        (game / "Spark.sh").write_text("#!/bin/sh\n")
        self.assertFalse(self.library.is_godot_windows_only(game))
        (game / "Spark.sh").unlink()
        (game / "Spark.x86_64").write_bytes(elf())
        self.assertFalse(self.library.is_godot_windows_only(game))
        (game / "Spark.x86_64").unlink()
        (game / "Spark.pck").unlink()
        self.assertFalse(self.library.is_godot_windows_only(game))

    def test_godot_windows_only_agrees_with_the_launcher(self):
        # The manager's quick check and sandbox-game-lib's godot_windows_only
        # must say the same, or the label, the Native Linux runtime row and
        # Engines... disagree with what Play does.
        layouts = {
            "plain": {},
            "steam library": {"libsteam_api.so": elf(kind=3)},
            "versioned library": {"libfoo.so.1": elf(kind=3)},
            "helper": {"crashpad_handler": elf()},
            "other machine": {"Spark.x86_64": elf(machine=40)},
            "no entry point": {"Spark.x86_64": elf(entry=0)},
            "own linux build": {"Spark.x86_64": elf()},
            "extensionless build": {"Spark": elf()},
            "unrelated server": {"server": elf()},
            "matching 32-bit build": {"server": elf(), "Spark.x86": elf32()},
            "truncated 64-bit build": {"Spark.x86_64": elf()[:52]},
            "script in another case": {"Start.SH": b"#!/bin/sh\n"},
        }
        lib = repo_path("sandbox-game-lib")
        for label, extra in layouts.items():
            with self.subTest(label):
                game = self.home / "parity" / label.replace(" ", "-")
                game.mkdir(parents=True)
                (game / "Spark.exe").write_bytes(b"MZ")
                (game / "Spark.pck").write_bytes(godot_pack("4.3.0"))
                for name, data in extra.items():
                    (game / name).write_bytes(data)
                result = subprocess.run(["bash", "-c", '. "$1"; godot_windows_only "$2"', "x",
                                         str(lib), str(game)],
                                        env={**os.environ, "HOME": str(self.home)},
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(self.library.is_godot_windows_only(game), result.returncode == 0,
                                 result.stderr)
        # The FIFO case: neither hangs, both say it is no export.
        fifo = self.home / "parity" / "fifo"
        fifo.mkdir()
        (fifo / "Spark.exe").write_bytes(b"MZ")
        os.mkfifo(fifo / "Spark.pck")
        self.assertFalse(self.library.is_godot_windows_only(fifo))
        # One list of helpers for both.
        text = (repo_path("sandbox-game-lib")).read_text()
        junk = re.search(r"^NATIVE_JUNK='([^']*)'", text, re.M).group(1)
        self.assertEqual(core.Library.NATIVE_JUNK.pattern, junk)
        names = re.search(r"^LOCALE_EMULATOR='([^']*)'", text, re.M).group(1)
        self.assertEqual(core.Library.LOCALE_EMULATOR.pattern, f"({names})[.]exe")

    def test_runtime_detects_and_keeps_the_engine_of_older_captures(self):
        game = self.native_game(self.home / "Games/Old")
        entry = dict(name="old", title="Old", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="")
        self.library.capture("old").mkdir(parents=True)
        self.library.save_entry(entry)
        with patch.object(self.library, "describe", return_value={"engine": "nwjs"}) as describe:
            self.assertEqual(self.library.runtime(entry), "RPG Maker MV/MZ · NW.js")
        describe.assert_called_once()
        saved = self.library.entry("old")
        self.assertEqual(saved["engine"], "nwjs")
        with patch.object(self.library, "describe", side_effect=AssertionError("Already detected")):
            self.assertEqual(self.library.runtime(saved), "RPG Maker MV/MZ · NW.js")
        # A missing game folder shows nothing rather than failing the library.
        # (runtime() updated ENTRY in place: the missing game has no engine yet.)
        gone = {key: value for key, value in entry.items() if key != "engine"}
        gone.update(name="gone", selection=str(self.home / "Games/Gone"))
        self.library.capture("gone").mkdir(parents=True)
        self.library.save_entry(gone)
        self.assertEqual(self.library.runtime(gone), "")

    def test_prefix_obsolete_only_for_a_native_game_with_a_leftover_prefix(self):
        game = self.native_game(self.home / "Games/Native")
        entry = dict(name="native", title="Native", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="native")
        capture = self.library.capture("native")
        capture.mkdir(parents=True)
        self.library.save_entry(entry)
        self.assertFalse(self.library.prefix_obsolete(entry))
        prefix = capture / "compat/pfx"
        prefix.mkdir(parents=True)
        self.assertTrue(self.library.prefix_obsolete(entry))
        # A runtime already known from the overview row is not detected again.
        with patch.object(self.library, "runtime", side_effect=AssertionError("Already known")):
            self.assertTrue(self.library.prefix_obsolete(entry, "Linux program"))
        # A link in place of compat or pfx is not a prefix this may touch.
        (capture / "compat").rename(capture / "real-compat")
        (capture / "compat").symlink_to(capture / "real-compat", target_is_directory=True)
        self.assertFalse(self.library.prefix_obsolete(entry))
        (capture / "compat").unlink()
        (capture / "real-compat").rename(capture / "compat")
        (capture / "compat/pfx").rename(capture / "compat/real-pfx")
        (capture / "compat/pfx").symlink_to(capture / "compat/real-pfx", target_is_directory=True)
        self.assertFalse(self.library.prefix_obsolete(entry))

    def test_prefix_obsolete_rejects_proton_and_unknown_runtimes(self):
        game = self.native_game(self.home / "Games/Native")
        entry = dict(name="native", title="Native", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="native")
        capture = self.library.capture("native")
        capture.mkdir(parents=True)
        (capture / "compat/pfx").mkdir(parents=True)
        self.library.save_entry(entry)
        self.assertTrue(self.library.prefix_obsolete(entry))
        for change in ({"kind": "windows"},
                       {"program": "/compat/pfx/drive_c/Game/Game.exe"},
                       {"engine": "unknown"}):
            with self.subTest(change=change):
                self.assertFalse(self.library.prefix_obsolete({**entry, **change}))
        self.library.save_preferences("native", {"scope": "game", "launch_with": "proton"})
        self.assertFalse(self.library.prefix_obsolete(entry))
        self.library.save_preferences("native", {"scope": "game", "launch_with": "auto"})
        self.assertTrue(self.library.prefix_obsolete(entry))
        # Proton runtime labels count even where uses_proton itself would not.
        with patch.object(self.library, "uses_proton", return_value=False):
            for label in (self.library.RUNTIMES["proton"], self.library.RENPY_PROTON,
                          self.library.GODOT_PROTON):
                with self.subTest(runtime=label):
                    self.assertFalse(self.library.prefix_obsolete(entry, label))

    def test_operate_runs_remove_prefix_in_the_backend(self):
        name = self.library.create("Game")["name"]
        with patch.object(core.subprocess, "Popen") as popen:
            process = popen.return_value
            process.communicate.return_value = ("removed", "")
            process.returncode = 0
            self.assertEqual(self.library.operate(name, "remove-prefix"), "removed")
        self.assertEqual(popen.call_args.args[0],
                         [str(self.library.backend), "--remove-prefix", name])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_operate_timeout_ends_the_backend_and_its_children(self):
        script = self.home / "sandbox-game"
        script.write_text(r"""#!/bin/bash
sleep 60 &
printf '%s\n' $! > "${0%/*}/child.pid"
wait
""")
        script.chmod(0o755)
        library = core.Library(script, ROOT, repo_path("Sandbox game"), home=self.home,
                               config=self.home / "config", data=self.home / "data")
        name = library.create("Game")["name"]
        with self.assertRaises(subprocess.TimeoutExpired):
            library.operate(name, "stop", timeout=2)
        pid = int((self.home / "child.pid").read_text())
        for _ in range(100):
            if not self.alive(pid):
                break
            time.sleep(0.05)
        self.assertFalse(self.alive(pid))

    def test_prefix_removal_report_names_what_was_kept(self):
        capture = Path("/home/user/game-sandboxes/game")
        output = ("moved Godot saves to home/.local/share/godot\n"
                  "kept other files games left in the prefix, laid out as on C:, in "
                  "/home/user/game-sandboxes/game/prefix-userdata:\n"
                  "  users/steamuser/AppData/Roaming/Studio\n"
                  "removed the Windows prefix of game; a later Proton launch makes a new one\n")
        lines, kept = core.prefix_removal_report(output, capture)
        self.assertEqual(kept, capture / "prefix-userdata")
        self.assertEqual(lines, [
            "Moved Godot saves to home/.local/share/godot",
            "Kept other files games left in the prefix, laid out as on C:, in "
            "/home/user/game-sandboxes/game/prefix-userdata:",
            "  users/steamuser/AppData/Roaming/Studio"])
        self.assertEqual(core.prefix_removal_report(
            "removed the Windows prefix of game; a later Proton launch makes a new one\n", capture),
            ([], None))

    def test_prefix_removal_report_trusts_only_the_kept_folder_name(self):
        # The capture path holds a real control character; stdout shows a "?"
        # for it, which must not be taken as the folder's own path.
        capture = Path("/home/us\x07r/game-sandboxes/game")
        line = ("kept other files games left in the prefix, laid out as on C:, in "
                "/home/us?r/game-sandboxes/game/prefix-userdata-2:\n"
                "  users/steamuser/Documents\n")
        lines, kept = core.prefix_removal_report(line, capture)
        self.assertEqual(kept, capture / "prefix-userdata-2")
        self.assertEqual(lines, [
            "Kept other files games left in the prefix, laid out as on C:, in "
            "/home/us?r/game-sandboxes/game/prefix-userdata-2:",
            "  users/steamuser/Documents"])
        for name in ("other", "prefix-userdata-x", "prefix-userdata-2/../other"):
            with self.subTest(name=name):
                _, kept = core.prefix_removal_report(
                    "kept other files games left in the prefix, laid out as on C:, in "
                    f"/home/user/game-sandboxes/game/{name}:\n", capture)
                self.assertIsNone(kept)

    def test_kept_prefix_data_lists_real_folders_in_order(self):
        name = self.library.create("Game")["name"]
        capture = self.library.capture(name)
        for folder in ("prefix-userdata-10", "prefix-userdata", "prefix-userdata-2"):
            (capture / folder).mkdir(parents=True)
        (capture / "prefix-userdata-3").write_text("not a folder")
        (capture / "prefix-userdata-4").symlink_to(self.home, target_is_directory=True)
        (capture / "prefix-userdata-x").mkdir()
        self.assertEqual([path.name for path in self.library.kept_prefix_data(name)],
                         ["prefix-userdata", "prefix-userdata-2", "prefix-userdata-10"])
        self.assertEqual(self.library.kept_prefix_data("no-such-sandbox"), [])

    def test_icon_discovery_does_not_follow_links_to_host_files(self):
        entry = self.library.create("game")
        original = self.home / "private.ico"
        original.write_bytes(b"private")
        (Path(entry["directory"]) / "icon.ico").symlink_to(original)
        self.assertEqual(self.library.icon_sources(entry), [])

    def native_game(self, path):
        path.mkdir(parents=True)
        (path / "play.sh").write_text("#!/bin/sh\n")
        return path

    def test_search_locations_persist_deduplicate_and_allow_unmounted_drives(self):
        drive = self.home / "unmounted drive"
        self.library.save_game_folders([drive, drive / "."])
        self.assertEqual(self.library.game_folders(), [drive])
        self.assertFalse(drive.exists())
        other = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"),
                             home=self.home, config=self.library.config)
        self.assertEqual(other.game_folders(), [drive])
        with self.assertRaisesRegex(ValueError, "absolute"):
            self.library.save_game_folders(["relative/games"])
        self.assertEqual(self.library.game_folders(), [drive])
        self.library.save_game_folders([])
        self.assertEqual(self.library.game_folders(), [])

    def test_refresh_finds_legacy_capture_by_folder_name_without_using_display_title(self):
        capture = self.library.capture("original-game")
        capture.mkdir(parents=True)
        core.atomic_write(capture / "manager.json", json.dumps({"title": "My custom title"}))
        location = self.home / "Games"
        game = self.native_game(location / "Native" / "Original -- Game")
        self.library.save_game_folders([location])
        entry, = self.library.refresh()
        self.assertEqual(entry["name"], "original-game")
        self.assertEqual(entry["title"], "My custom title")
        self.assertEqual(entry["directory"], str(game))
        self.assertEqual(self.library.entries(), [entry])

    def test_manual_and_automatic_locate_replace_the_fallback_display_name(self):
        root = self.home / "Games"
        for name, folder in (("manual-game", "Manual Game"), ("automatic-game", "Automatic Game")):
            self.library.capture(name).mkdir(parents=True)
            self.native_game(root / folder)
        manual = next(e for e in self.library.entries() if e["name"] == "manual-game")
        updated = self.library.reconnect(manual, root / "Manual Game")
        self.assertEqual(updated["title"], "Manual Game")
        self.library.save_game_folders([root])
        entries = {e["name"]: e for e in self.library.refresh()}
        self.assertEqual(entries["automatic-game"]["title"], "Automatic Game")
        self.assertEqual(entries["manual-game"]["title"], "Manual Game")
        for name, entry in entries.items():
            saved = core.read_json(self.library.capture(name) / "manager.json")
            self.assertEqual(saved["title"], entry["title"])
            self.assertEqual(entry["name"], name)

    def test_refresh_repairs_display_names_for_previously_located_games(self):
        game = self.native_game(self.home / "Games/Original Game")
        entry = dict(name="original-game", title="original-game", kind="existing",
                     directory=str(game), selection=str(game), program="", arguments="")
        self.library.capture("original-game").mkdir(parents=True)
        self.library.save_entry(entry)
        with patch.object(self.library, "describe", side_effect=AssertionError("Already located")):
            updated, = self.library.refresh()
        self.assertEqual(updated["title"], "Original Game")
        self.assertEqual(updated["directory"], str(game))

    def test_explicit_display_name_equal_to_sandbox_name_is_preserved(self):
        self.library.capture("original-game").mkdir(parents=True)
        entry, = self.library.entries()
        entry.update(title_custom=True)
        self.library.save_entry(entry)
        game = self.native_game(self.home / "Games/Original Game")
        self.library.save_game_folders([game.parent])
        updated, = self.library.refresh()
        self.assertEqual(updated["title"], "original-game")
        self.assertEqual(self.library.entries()[0]["title"], "original-game")
        self.assertEqual(self.library.add_existing(game, entry["name"])["title"], "original-game")

    def test_managed_install_titles_do_not_use_the_internal_game_folder_name(self):
        entry = self.library.create("managed-game")
        updated, = self.library.refresh()
        self.assertEqual(updated["title"], entry["title"])

    def test_moved_launcher_reconnect_keeps_metadata_settings_and_saves(self):
        old = self.native_game(self.home / "old" / "Original game")
        entry = self.library.add_existing(old / "play.sh")
        entry.update(title="Renamed title", arguments="--test", custom="keep")
        self.library.save_entry(entry)
        self.library.update_settings(entry["name"], {"net": "1"})
        save = self.library.capture(entry["name"]) / "home/save.dat"
        save.parent.mkdir()
        save.write_text("progress")
        root = self.home / "new"
        root.mkdir()
        moved = root / old.name
        old.rename(moved)
        self.library.save_game_folders([root])
        updated, = self.library.refresh()
        self.assertEqual(updated["selection"], str(moved / "play.sh"))
        self.assertEqual(updated["directory"], str(moved))
        for key in ("name", "title", "program", "arguments", "custom"):
            self.assertEqual(updated[key], entry[key])
        self.assertEqual(self.library.settings(entry["name"])["net"], "1")
        self.assertEqual(save.read_text(), "progress")

    def test_ambiguous_matches_need_a_choice_and_manual_reconnect_preserves_details(self):
        capture = self.library.capture("same-game")
        capture.mkdir(parents=True)
        entry, = self.library.entries()
        entry.update(title="Custom title", arguments="--keep")
        self.library.save_entry(entry)
        games = [self.native_game(self.home / parent / "Same Game") for parent in ("one", "two")]
        self.library.save_game_folders([self.home / "one", self.home / "two", self.home / "one"])
        self.assertEqual(self.library.find_game_folders([entry])[entry["name"]], sorted(map(str, games)))
        self.assertEqual(self.library.refresh(), [entry])
        chosen = self.library.reconnect(entry, games[1])
        self.assertEqual(chosen["directory"], str(games[1]))
        self.assertEqual(chosen["title"], "Custom title")
        self.assertEqual(chosen["arguments"], "--keep")

    def test_search_leaves_valid_internal_and_unavailable_games_alone(self):
        internal = self.library.create("Managed")
        outside = self.native_game(self.home / "original" / "External")
        external = self.library.add_existing(outside)
        root = self.home / "other"
        self.native_game(root / "External")
        self.native_game(root / "Managed")
        self.library.save_game_folders([root, self.home / "unmounted"])
        self.assertEqual(self.library.refresh(), sorted([internal, external], key=lambda e: e["title"].casefold()))
        outside.rename(outside.with_name("renamed"))
        self.library.save_game_folders([self.home / "unmounted"])
        self.assertEqual(self.library.refresh(), self.library.entries())

    def test_search_skips_symlinks_sandbox_contents_and_deep_folders(self):
        capture = self.library.capture("find-me")
        capture.mkdir(parents=True)
        entry, = self.library.entries()
        root = self.home / "search"
        root.mkdir()
        outside = self.native_game(self.home / "private" / "Find Me")
        (root / "Find Me").symlink_to(outside, target_is_directory=True)
        self.native_game(root / "one/two/three/Find Me")
        self.native_game(capture / "game/Find Me")
        self.library.save_game_folders([root, capture])
        self.assertEqual(self.library.find_game_folders([entry]), {entry["name"]: []})
        # The configured root itself and the third level are included.
        allowed = self.native_game(root / "one/two/Find Me")
        self.assertEqual(self.library.find_game_folders([entry]), {entry["name"]: [str(allowed)]})

    def test_matching_requires_a_supported_game_and_confined_selected_launcher(self):
        old = self.native_game(self.home / "old" / "Original game")
        entry = self.library.add_existing(old / "play.sh")
        root = self.home / "new"
        candidate = root / old.name
        candidate.mkdir(parents=True)
        (candidate / "play.sh").symlink_to(old / "play.sh")
        self.library.save_game_folders([root])
        self.assertEqual(self.library.find_game_folders([entry]), {entry["name"]: []})
        (candidate / "play.sh").unlink()
        entry.update(selection=str(self.home / "absent/Original game"), directory=str(self.home / "absent/Original game"))
        self.assertEqual(self.library.find_game_folders([entry]), {entry["name"]: []})

    def test_folder_index_reuses_listings_and_names_until_a_nested_move(self):
        root = self.home / "Games"
        nested = root / "Shelf/Series"
        nested.mkdir(parents=True)
        (root / "Other").mkdir()
        self.library.save_game_folders([root])
        self.library.capture("find-me").mkdir(parents=True)
        entry = self.library.entry("find-me")
        self.assertEqual(self.library.find_game_folders([entry]), {"find-me": []})

        other = core.Library(self.library.backend, ROOT, self.library.launcher,
                             home=self.home, config=self.library.config)
        with patch.object(os, "scandir", wraps=os.scandir) as scan, \
                patch.object(other, "sandbox_names", wraps=other.sandbox_names) as names:
            self.assertEqual(other.find_game_folders([entry]), {"find-me": []})
            scan.assert_not_called()
            names.assert_not_called()
            (nested / "Unrelated").mkdir()
            self.assertEqual(other.find_game_folders([entry]), {"find-me": []})
            scan.assert_called_once_with(nested)
            names.assert_called_once_with(["Unrelated"])

        moved = self.native_game(nested / "Find Me")
        updated, = other.refresh()
        self.assertEqual(updated["directory"], str(moved))
        moved.rename(nested / "Moved")
        self.assertEqual(other.find_game_folders([updated]), {"find-me": []})

    def test_folder_index_rescan_and_bad_cache(self):
        root = self.home / "Games"
        game = self.native_game(root / "Find Me")
        self.library.capture("find-me").mkdir(parents=True)
        self.library.save_game_folders([root])
        entry = self.library.entry("find-me")
        for _ in range(2):
            self.assertEqual(self.library.find_game_folders([entry]), {"find-me": [str(game)]})
            self.library.folder_index.write_text("{")
        self.library.entries(rescan=True)
        self.assertFalse(self.library.folder_index.exists())
        self.library.folder_index.mkdir()
        self.assertEqual(self.library.find_game_folders([entry]), {"find-me": [str(game)]})

    def test_folder_index_rechecks_leaf_and_name_map(self):
        helpers = self.home / "helpers"
        helpers.mkdir()
        script = helpers / "sandbox-game-lib"
        shutil.copyfile(repo_path("sandbox-game-lib"), script)
        self.library.helpers = helpers
        self.library.capture("alias").mkdir(parents=True)
        entry = self.library.entry("alias")
        root = self.home / "Games"
        game = self.native_game(root / "Shelf/Series/Find Me")
        self.library.save_game_folders([root])
        self.assertEqual(self.library.find_game_folders([entry]), {"alias": []})
        script.write_text(script.read_text().replace('    # ["NIKKE"]="nikke"',
                                                     '    ["Find Me"]="alias"'))
        self.assertEqual(self.library.find_game_folders([entry]), {"alias": [str(game)]})
        outside = self.home / "Outside"
        game.rename(outside)
        game.symlink_to(outside, target_is_directory=True)
        self.assertEqual(self.library.find_game_folders([entry]), {"alias": []})

    def test_overlapping_search_roots_each_get_their_full_search_depth(self):
        self.library.capture("find-me").mkdir(parents=True)
        entry, = self.library.entries()
        root = self.home / "search"
        nested = root / "one/two"
        game = self.native_game(nested / "three/four/Find Me")
        for locations in ([nested, root], [root, nested]):
            self.library.save_game_folders(locations)
            self.assertEqual(self.library.find_game_folders([entry]), {entry["name"]: [str(game)]})

    def test_reconnect_keeps_details_edited_while_search_was_running(self):
        self.library.capture("game").mkdir(parents=True)
        entry, = self.library.entries()
        edited = {**entry, "title": "New title", "arguments": "--keep"}
        self.library.save_entry(edited)
        game = self.native_game(self.home / "games/Game")
        updated = self.library.reconnect(entry, game)
        self.assertEqual(updated["title"], edited["title"])
        self.assertEqual(updated["arguments"], edited["arguments"])

    def test_refresh_does_not_overwrite_a_location_changed_during_search(self):
        self.library.capture("game").mkdir(parents=True)
        entry, = self.library.entries()
        automatic = self.native_game(self.home / "automatic/Game")
        manual = self.native_game(self.home / "manual/Game")
        def search(entries):
            self.library.reconnect(entry, manual)
            return {entry["name"]: {str(automatic): str(automatic)}}
        with patch.object(self.library, "search_game_folders", side_effect=search):
            updated, = self.library.refresh()
        self.assertEqual(updated["directory"], str(manual))

    def test_writes_do_not_wait_for_a_folder_search(self):
        # A game started during the first search of the day must not wait for it.
        self.library.capture("game").mkdir(parents=True)
        walking, release = threading.Event(), threading.Event()
        def search(entries):
            walking.set()
            release.wait(10)
            return {}
        with patch.object(self.library, "search_game_folders", side_effect=search):
            refresh = threading.Thread(target=self.library.refresh)
            refresh.start()
            try:
                self.assertTrue(walking.wait(10))
                writer = threading.Thread(target=self.library.update_entry, args=("game",),
                                          kwargs={"arguments": "--x"})
                writer.start()
                writer.join(5)
                self.assertFalse(writer.is_alive(), "update_entry waited for the folder search")
            finally:
                release.set()
                refresh.join(10)
        self.assertEqual(self.library.entry("game")["arguments"], "--x")

    def test_a_folder_located_by_hand_during_search_is_not_taken(self):
        for name in ("foo", "bar"):
            self.library.capture(name).mkdir(parents=True)
        game = self.native_game(self.home / "Games/Foo")
        foo, bar = (self.library.entry(name) for name in ("foo", "bar"))
        def search(entries):
            self.library.reconnect(bar, game)
            return {"foo": {str(game): str(game)}, "bar": {}}
        with patch.object(self.library, "search_game_folders", side_effect=search):
            entries = {e["name"]: e for e in self.library.refresh()}
        self.assertEqual(entries["foo"]["directory"], "")
        self.assertEqual(self.library.entry("bar")["directory"], str(game))

    def test_a_game_relocated_during_search_keeps_its_new_volume(self):
        old, new = self.home / "old-drive/Games/Foo", self.home / "new-drive/Games/Foo"
        old_game, new_game = self.native_game(old), self.native_game(new)
        self.library.capture("foo").mkdir(parents=True)
        entry = dict(name="foo", title="Foo", kind="existing", directory=str(old),
                     selection=str(old_game), program="", arguments="", engine="native")
        self.library.save_entry(entry)
        def search(entries):
            self.library.reconnect(self.library.entry("foo"), new_game)
            return {}
        with patch.object(self.library, "search_game_folders", side_effect=search), \
                patch.object(core, "mount_point", side_effect=lambda path: Path(path).parents[1]):
            updated, = self.library.refresh()
        self.assertEqual(updated["directory"], str(new_game))
        self.assertEqual(updated["volume"], str(self.home / "new-drive"))
        self.assertEqual(self.library.entry("foo")["volume"], str(self.home / "new-drive"))

    def test_a_game_saved_as_proton_that_now_runs_natively_is_detected_on_refresh(self):
        # An Enigma Virtual Box-packed RPG Maker MV/MZ game, played under
        # Proton before such games ran on NW.js.
        game = self.home / "Games/Foo"
        game.mkdir(parents=True)
        exe = game / "Game.exe"
        exe.write_bytes(evb_exe([evb_folder("%DEFAULT FOLDER%", evb_stored("package.json", b"{}"))]))
        self.library.capture("foo").mkdir(parents=True)
        (self.library.capture("foo") / "compat/pfx").mkdir(parents=True)
        entry = dict(name="foo", title="Foo", kind="existing", directory=str(game),
                     selection=str(exe), program="", arguments="", engine="proton",
                     volume="/")
        self.library.save_entry(entry)
        updated, = self.library.refresh()
        self.assertEqual(updated["engine"], "nwjs")
        self.assertEqual(self.library.entry("foo")["engine"], "nwjs")
        self.assertEqual(self.library.runtime(updated), "RPG Maker MV/MZ · NW.js")
        self.assertTrue(self.library.prefix_obsolete(updated))

    def test_an_evb_game_saved_as_proton_is_detected_without_a_prefix(self):
        # Never launched under Proton, or its prefix removed already: the
        # packed game still runs on NW.js and must not stay labelled Proton.
        game = self.home / "Games/Foo"
        game.mkdir(parents=True)
        exe = game / "Game.exe"
        exe.write_bytes(evb_exe([evb_folder("%DEFAULT FOLDER%", evb_stored("package.json", b"{}"))]))
        self.library.capture("foo").mkdir(parents=True)
        entry = dict(name="foo", title="Foo", kind="existing", directory=str(game),
                     selection=str(exe), program="", arguments="", engine="proton",
                     volume="/")
        self.library.save_entry(entry)
        updated, = self.library.refresh()
        self.assertEqual(updated["engine"], "nwjs")
        self.assertEqual(self.library.entry("foo")["engine"], "nwjs")
        self.assertEqual(self.library.runtime(updated), "RPG Maker MV/MZ · NW.js")

    def test_a_package_nw_folder_saved_as_proton_is_detected(self):
        # The app unpacked in a package.nw folder beside the Windows NW.js's
        # .exe, without the runtime's own files there.
        game = self.home / "Games/Foo"
        (game / "package.nw").mkdir(parents=True)
        (game / "package.nw/package.json").write_text("{}")
        (game / "Game.exe").write_bytes(b"MZ" + bytes(100))
        self.library.capture("foo").mkdir(parents=True)
        entry = dict(name="foo", title="Foo", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="proton", volume="/")
        self.library.save_entry(entry)
        self.assertEqual(self.library.refresh()[0]["engine"], "nwjs")

    def test_a_game_still_under_proton_is_not_detected_again_without_a_prefix(self):
        game = self.native_game(self.home / "Games/Foo")
        self.library.capture("foo").mkdir(parents=True)
        entry = dict(name="foo", title="Foo", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="", engine="proton", volume="/")
        self.library.save_entry(entry)
        with patch.object(self.library, "describe", side_effect=AssertionError("No prefix")):
            self.assertEqual(self.library.refresh()[0]["engine"], "proton")

    def test_game_on_an_unplugged_drive_keeps_its_location(self):
        drive = self.home / "drive"
        entry = self.library.add_existing(self.native_game(drive / "Games/Foo"))
        copy = self.native_game(self.home / "Games/Foo")
        self.library.save_game_folders([self.home / "Games", drive / "Games"])
        # Recorded on a drive that is now gone: its mount point is not mounted.
        self.library.update_entry(entry["name"], volume=str(drive))
        shutil.rmtree(drive)
        self.assertEqual(self.library.folder_state(self.library.entry(entry["name"])), "unavailable")
        updated, = self.library.refresh()
        self.assertEqual(updated["directory"], str(drive / "Games/Foo"))
        # On a volume still mounted, the game itself is gone: search for it.
        self.library.update_entry(entry["name"], volume="/")
        updated, = self.library.refresh()
        self.assertEqual(updated["directory"], str(copy))

    def test_unplugged_drive_without_recorded_volume_is_not_missing(self):
        self.library.capture("foo").mkdir(parents=True)
        self.library.update_entry("foo", selection=str(self.home / "drive/Games/Foo"),
                                  directory=str(self.home / "drive/Games/Foo"))
        self.native_game(self.home / "Games/Foo")
        self.library.save_game_folders([self.home / "Games"])
        with patch.object(core, "fstab_mount_points", return_value=[self.home / "drive"]):
            self.assertEqual(self.library.refresh()[0]["directory"], str(self.home / "drive/Games/Foo"))
        with patch.object(core, "fstab_mount_points", return_value=[]), \
                patch.object(core, "REMOVABLE_ROOTS", (self.home / "drive",)):
            self.assertEqual(self.library.refresh()[0]["directory"], str(self.home / "drive/Games/Foo"))
        with patch.object(core, "fstab_mount_points", return_value=[]):
            self.assertEqual(self.library.refresh()[0]["directory"], str(self.home / "Games/Foo"))

    def test_a_folder_several_sandboxes_match_is_left_to_locate(self):
        for name in ("foo", "foo-2"):
            self.library.capture(name).mkdir(parents=True)
            self.library.update_entry(name, selection=str(self.home / name / "Foo"),
                                      directory=str(self.home / name / "Foo"), volume="/")
        self.native_game(self.home / "Games/Foo")
        self.library.save_game_folders([self.home / "Games"])
        self.assertEqual(sorted(e["directory"] for e in self.library.refresh()),
                         sorted([str(self.home / "foo/Foo"), str(self.home / "foo-2/Foo")]))

    def test_a_folder_another_sandbox_uses_is_not_taken(self):
        game = self.native_game(self.home / "Games/Foo")
        present = self.library.add_existing(game)
        self.library.capture("other").mkdir(parents=True)
        self.library.update_entry("other", selection=str(self.home / "old/Foo"),
                                  directory=str(self.home / "old/Foo"), volume="/")
        self.library.save_game_folders([self.home / "Games"])
        entries = {e["name"]: e for e in self.library.refresh()}
        self.assertEqual(entries["other"]["directory"], str(self.home / "old/Foo"))
        self.assertEqual(entries[present["name"]]["directory"], str(game))

    def test_name_map_and_sandbox_game_naming_match_legacy_sandboxes(self):
        helpers = self.home / "helpers"
        helpers.mkdir()
        (helpers / "sandbox-game-lib").write_text((repo_path("sandbox-game-lib")).read_text().replace(
            '    # ["NIKKE"]="nikke"', '    ["Doki Doki"]="mygame"'))
        library = core.Library(repo_path("sandbox-game"), helpers, repo_path("Sandbox game"),
                               home=self.home, config=self.home / "config")
        library.capture("mygame").mkdir(parents=True)
        game = self.native_game(self.home / "Games/Doki Doki")
        library.save_game_folders([self.home / "Games"])
        entry, = library.refresh()
        self.assertEqual(entry["directory"], str(game))

    def test_refresh_shows_a_concurrently_located_game_with_its_display_title(self):
        self.library.capture("game").mkdir(parents=True)
        entry, = self.library.entries()
        automatic = self.native_game(self.home / "automatic/Game")
        manual = self.native_game(self.home / "manual/Some Game")
        def search(entries):
            self.library.reconnect(entry, manual)
            # As before the reconnect stored the folder's name.
            self.library.update_entry(entry["name"], title=entry["name"])
            return {entry["name"]: {str(automatic): str(automatic)}}
        with patch.object(self.library, "search_game_folders", side_effect=search):
            updated, = self.library.refresh()
        self.assertEqual(updated["title"], "Some Game")

    def test_update_entry_changes_only_the_given_fields(self):
        self.library.capture("game").mkdir(parents=True)
        shown, = self.library.entries()
        game = self.native_game(self.home / "games/Game")
        self.library.reconnect(shown, game)
        updated = self.library.update_entry(shown["name"], arguments="--x")
        self.assertEqual(updated["directory"], str(game))
        self.assertEqual(updated["arguments"], "--x")
        self.assertNotIn("title_custom", core.read_json(self.library.capture("game") / "manager.json"))

    def test_update_entry_serializes_read_modify_write(self):
        self.library.capture("game").mkdir(parents=True)
        shown, = self.library.entries()
        original = self.library.load_entry
        entered, second_loaded, release = threading.Event(), threading.Event(), threading.Event()
        def load(capture, display=True):
            if not display and threading.current_thread().name == "first":
                entered.set()
                release.wait(5)
            elif not display and threading.current_thread().name == "second":
                second_loaded.set()
            return original(capture, display)
        def update(name, **changes):
            self.library.update_entry(shown["name"], **changes)
        first = threading.Thread(target=update, args=("first",), kwargs={"arguments": "--x"},
                                 name="first")
        second = threading.Thread(target=update, args=("second",), kwargs={"title": "Renamed",
                                                                          "title_custom": True},
                                  name="second")
        with patch.object(self.library, "load_entry", side_effect=load):
            first.start()
            self.assertTrue(entered.wait(5))
            second.start()
            second_loaded.wait(0.2)
            release.set()
            first.join(10)
            second.join(10)
        self.assertFalse(first.is_alive() or second.is_alive())
        saved = self.library.entry(shown["name"])
        self.assertEqual(saved["arguments"], "--x")
        self.assertEqual(saved["title"], "Renamed")
        self.assertTrue(saved["title_custom"])

    def test_symlink_loops_are_skipped_without_losing_the_library(self):
        healthy = self.library.create("healthy")
        loop = self.home / "loop"
        loop.mkdir()
        (loop / "a").symlink_to(loop / "b")
        (loop / "b").symlink_to(loop / "a")
        capture = self.library.capture("broken")
        capture.mkdir()
        core.atomic_write(capture / "manager.json", json.dumps({
            "title": "Broken", "kind": "existing", "directory": str(loop / "a"),
            "selection": str(loop / "a")}))
        search = self.home / "Games"
        self.library.save_game_folders([loop / "a", search])
        self.assertEqual(self.library.game_folders(), [search])
        broken = self.library.entry("broken")
        self.assertEqual(self.library.installation(broken), "external")
        entries = {entry["name"]: entry for entry in self.library.refresh()}
        self.assertIn(healthy["name"], entries)
        self.assertIn("broken", entries)

    def test_log_reading_replaces_nuls_and_reports_unreadable_files(self):
        entry = self.library.create("game")
        log = self.library.log_path(entry["name"])
        log.write_bytes(b"before\x00after")
        text = self.library.read_log(entry["name"])
        self.assertEqual(text, "before\ufffdafter")
        self.assertNotIn("\x00", text)
        log.unlink()
        log.mkdir()
        text = self.library.read_log(entry["name"])
        self.assertIn("Cannot read the launch log", text)

    def test_a_folder_the_game_made_unreadable_reports_an_unreadable_log(self):
        entry = self.library.create("game")
        capture = self.library.capture(entry["name"])
        self.library.log_path(entry["name"]).write_text("log")
        capture.chmod(0)
        self.addCleanup(capture.chmod, 0o700)
        self.assertIn("Cannot read the launch log", self.library.read_log(entry["name"]))

    def test_preferences_saves_are_serialized_and_leave_no_stray_files(self):
        name = self.library.create("game")["name"]
        errors = []
        def save(key):
            try:
                self.library.save_preferences(name, {"scope": "game", key: "1"})
            except Exception as error:  # recorded for the assertion below
                errors.append(error)
        threads = [threading.Thread(target=save, args=(key,)) for key in ("net", "hdr")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(20)
        self.assertEqual(errors, [])
        values = self.library.scope_settings(name)
        self.assertEqual((values.get("net"), values.get("hdr")), ("1", "1"))
        games = self.library.config / "games"
        self.assertEqual(sorted(path.name for path in games.iterdir()), [name])
        self.assertFalse(list(games.glob(".*.tmp.*")))

    def test_preferences_save_waits_for_the_target_lock(self):
        name = self.library.create("game")["name"]
        locks = self.library.config / ".locks"
        locks.mkdir(parents=True)
        fd = os.open(locks / f"game-{name}", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        started, finished = threading.Event(), threading.Event()
        def save():
            started.set()
            self.library.save_preferences(name, {"scope": "game", "net": "1"})
            finished.set()
        thread = threading.Thread(target=save)
        thread.start()
        self.assertTrue(started.wait(5))
        self.assertFalse(finished.wait(0.3))
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertTrue(finished.wait(20))
        thread.join(10)
        self.assertEqual(self.library.scope_settings(name)["net"], "1")

    def test_notification_fallback_marks_an_option_like_title_as_data(self):
        import runpy
        module = runpy.run_path(str(repo_path("sandbox-manager")))
        calls = []
        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 2 if len(calls) == 1 else 0, b"", b"")
        with patch("subprocess.run", side_effect=run):
            module["show"]("error", "-weird-title", "body")
        self.assertEqual(calls[-1], ["notify-send", "--", "-weird-title", "body"])

    def test_search_location_paths_are_checked_without_the_disk(self):
        self.assertEqual(self.library.game_folder_path(" ~/Games "), Path.home() / "Games")
        for text in ("", "relative", "/a\0b"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.library.game_folder_path(text)

    def icon_library(self):
        """A library whose icon extractor never runs: _run_icon is patched in each test."""
        helpers = self.home / "helpers"
        helpers.mkdir()
        (helpers / "sandbox-game-icon").write_text("")
        library = core.Library(repo_path("sandbox-game"), helpers, repo_path("Sandbox game"),
                               home=self.home, config=self.home / "config")
        entry = library.create("game")
        for name in ("a.exe", "b.exe"):
            (Path(entry["directory"]) / name).write_bytes(b"MZ")
        return library, entry

    @staticmethod
    def finished(code, output=b""):
        return subprocess.CompletedProcess([], code, output, b"")

    def test_icon_failures_of_the_environment_are_not_remembered(self):
        library, entry = self.icon_library()
        metadata = library.capture(entry["name"]) / "icon.json"
        for failure in (OSError("no bwrap"), self.finished(1), self.finished(-11)):
            expectation = patch.object(library, "_run_icon", side_effect=failure) \
                if isinstance(failure, BaseException) \
                else patch.object(library, "_run_icon", return_value=failure)
            with self.subTest(failure=failure), expectation as run:
                self.assertIsNone(library.icon(entry))
                self.assertEqual(run.call_count, 1 if isinstance(failure, OSError) else 2)
                self.assertFalse(metadata.exists())
        # Every file answered: that is remembered, and nothing runs again.
        with patch.object(library, "_run_icon", return_value=self.finished(library.NO_ICON)) as run:
            self.assertIsNone(library.icon(entry))
            self.assertEqual(run.call_count, 2)
        self.assertFalse(json.loads(metadata.read_text())["found"])
        with patch.object(library, "_run_icon") as run:
            self.assertIsNone(library.icon(entry))
            run.assert_not_called()

    def test_a_slow_file_does_not_stop_the_others_or_get_remembered(self):
        library, entry = self.icon_library()
        slow = subprocess.TimeoutExpired("bwrap", 5)
        with patch.object(library, "_run_icon",
                          side_effect=[slow, self.finished(library.NO_ICON)]) as run:
            self.assertIsNone(library.icon(entry))
            self.assertEqual(run.call_count, 2)
        self.assertFalse((library.capture(entry["name"]) / "icon.json").exists())
        with patch.object(library, "_run_icon", side_effect=[slow, self.finished(0, PNG)]):
            path = library.icon(entry)
        self.assertEqual(path.read_bytes(), PNG)

    def test_updating_the_extractor_retries_a_cached_missing_icon(self):
        library, entry = self.icon_library()
        with patch.object(library, "_run_icon", return_value=self.finished(library.NO_ICON)):
            self.assertIsNone(library.icon(entry))
        helper = library.helpers / "sandbox-game-icon"
        helper.write_text("updated decoder")
        with patch.object(library, "_run_icon", return_value=self.finished(0, PNG)) as run:
            self.assertEqual(library.icon(entry).read_bytes(), PNG)
            run.assert_called_once()

    def test_deleted_and_outdated_icon_images_are_made_again(self):
        library, entry = self.icon_library()
        with patch.object(library, "_run_icon", return_value=self.finished(0, icon_png(10))):
            first = library.icon(entry)
        first.unlink()
        with patch.object(library, "_run_icon", return_value=self.finished(0, icon_png(20))) as run:
            self.assertEqual(library.icon(entry).read_bytes(), icon_png(20))
            run.assert_called_once()
        os.utime(Path(entry["directory"]) / "a.exe", ns=(1, 1))
        with patch.object(library, "_run_icon", return_value=self.finished(0, icon_png(30))):
            second = library.icon(entry)
        self.assertNotEqual(second, first)
        self.assertEqual(sorted(path.name for path in second.parent.iterdir()), [second.name])

    def test_icon_decoder_reads_the_checked_file_not_its_path(self):
        library, entry = self.icon_library()
        with patch.object(library, "_run_icon", return_value=self.finished(library.NO_ICON)) as run:
            library.icon(entry)
        for call in run.call_args_list:
            words, fd = call.args
            self.assertIsInstance(fd, int)
            self.assertFalse([word for word in words if word.endswith(".exe")])
        # A folder swapped for a link after listing: the opened file is outside.
        game = Path(entry["directory"])
        sub = game / "sub"
        sub.mkdir()
        (sub / "icon.png").write_bytes(b"png")
        listed = sub / "icon.png"
        outside = self.home / "private"
        outside.mkdir()
        (outside / "icon.png").write_bytes(b"private")
        shutil.rmtree(sub)
        sub.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            library.open_icon_file(listed, [game])
        (game / "link.png").symlink_to(game / "a.exe")
        with self.assertRaises(OSError):
            library.open_icon_file(game / "link.png", [game])
        os.close(library.open_icon_file(game / "a.exe", [game]))

    def test_icon_roots_stay_put_when_a_game_swaps_them_for_links(self):
        entry = self.library.create("game")
        drive = self.library.capture(entry["name"]) / "compat/pfx/drive_c"
        folder = drive / "Game"
        folder.mkdir(parents=True)
        (folder / "play.exe").write_bytes(b"MZ")
        (folder / "icon.png").write_bytes(b"icon")
        entry["program"] = "/compat/pfx/drive_c/Game/play.exe"
        sources, roots = self.library.icon_files(entry)
        self.assertIn(folder / "icon.png", sources)
        outside = self.home / "private"
        outside.mkdir()
        (outside / "icon.png").write_bytes(b"private")
        # The game swaps the folder it can write for a link to a host folder:
        # the drive below the sandbox folder is the trusted root, not that.
        shutil.rmtree(folder)
        folder.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            self.library.open_icon_file(folder / "icon.png", roots)

    def test_icons_are_not_written_back_for_a_deleted_sandbox(self):
        library, entry = self.icon_library()
        capture = library.capture(entry["name"])
        def delete_then_answer(*args, **kwargs):
            shutil.rmtree(capture)
            return self.finished(0, PNG)
        with patch.object(library, "_run_icon", side_effect=delete_then_answer):
            self.assertIsNone(library.icon(entry))
        self.assertFalse(capture.exists())

    def test_updates_do_not_recreate_a_deleted_sandbox(self):
        entry = self.library.create("game")
        shutil.rmtree(self.library.capture(entry["name"]))
        with self.assertRaisesRegex(ValueError, "no longer exists"):
            self.library.update_entry(entry["name"], arguments="--x")
        self.assertFalse(self.library.capture(entry["name"]).exists())

    def test_runtime_detection_for_a_deleted_sandbox_writes_nothing(self):
        game = self.native_game(self.home / "Games/Old")
        entry = dict(name="old", title="Old", kind="existing", directory=str(game),
                     selection=str(game), program="", arguments="")
        self.library.capture("old").mkdir(parents=True)
        self.library.save_entry(entry)
        shutil.rmtree(self.library.capture("old"))
        with patch.object(self.library, "describe", return_value={"engine": "nwjs"}):
            self.assertEqual(self.library.runtime(entry), "RPG Maker MV/MZ · NW.js")
        self.assertFalse(self.library.capture("old").exists())

    def test_import_uses_canonical_detection_and_explicit_name_for_old_captures(self):
        game = self.home / "games" / "Native Game"
        game.mkdir(parents=True)
        (game / "play.sh").write_text("#!/bin/sh\n")
        entry = self.library.add_existing(game, "old-capture")
        command, env = self.library.command(entry)
        self.assertEqual(command, [str(repo_path("Sandbox game"))])
        self.assertEqual(env["SANDBOX_GAME_NAME"], "old-capture")
        self.assertEqual(env["SANDBOX_BACKEND"], str(repo_path("sandbox-game")))
        self.assertEqual(env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"], str(game))

    def test_a_game_folder_with_line_breaks_is_not_passed_as_several_paths(self):
        game = self.native_game(self.home / "Game\nOther")
        entry = self.library.add_existing(game, "line-break-game")
        with self.assertRaisesRegex(ValueError, "line breaks"):
            self.library.command(entry)

    def test_native_binary_exports_can_be_imported_and_automatically_located(self):
        root = self.home / "Games"
        for filename, name in (("Game.x86_64", "godot-export"), ("Game", "native-export")):
            game = root / name
            game.mkdir(parents=True)
            binary = game / filename
            shutil.copyfile("/bin/true", binary)
            binary.chmod(0o644)
            (game / "Game.pck").write_bytes(b"pack")
            for selection in (game, binary):
                with self.subTest(selection=selection):
                    entry = self.library.add_existing(selection)
                    self.assertEqual(entry["engine"], "native")
                    self.assertEqual(entry["directory"], str(game))
            # Simulate a legacy capture with no recorded install location.
            (self.library.capture(entry["name"]) / "manager.json").unlink()
        self.library.save_game_folders([root])
        for entry in self.library.refresh():
            self.assertEqual(entry["engine"], "native")
            self.assertTrue(Path(entry["directory"]).is_dir())
            command, env = self.library.command(entry)
            self.assertEqual(command, [str(repo_path("Sandbox game"))])
            self.assertEqual(env["NAUTILUS_SCRIPT_SELECTED_FILE_PATHS"], entry["directory"])

    def test_shared_libraries_data_and_external_symlinks_are_not_native_launchers(self):
        game = self.home / "Games/Not runnable"
        game.mkdir(parents=True)
        (game / "Game.pck").write_bytes(b"pack")
        # A shared object's ELF header has no program entry point.
        header = bytearray(Path("/bin/true").read_bytes()[:64])
        header[24:32] = bytes(8)
        (game / "library").write_bytes(header)
        shutil.copyfile("/bin/true", game / "libgame.so")
        (game / "outside.x86_64").symlink_to("/bin/true")
        (game / "fake.x86_64").write_bytes(b"\x7fELF")
        self.assertEqual(self.library.describe(game, "test")["engine"], "")
        with self.assertRaisesRegex(ValueError, "No supported game"):
            self.library.add_existing(game)

    def native_binaries(self, game):
        result = subprocess.run(["bash", "-c", '. "$1" && native_binaries "$2"', "test",
                                 str(repo_path("sandbox-game-lib")), str(game)],
                                capture_output=True, text=True, check=True)
        return [Path(line).name for line in result.stdout.splitlines()]

    @staticmethod
    def elf(path, machine=None, size=0):
        data = bytearray(Path("/bin/true").read_bytes()) + bytes(size)
        if machine is not None:
            data[18:20] = machine.to_bytes(2, "little")
        path.write_bytes(data)
        path.chmod(0o644)

    def test_a_linux_helper_does_not_take_over_other_engines(self):
        # An mkxp-z unpacked into an RPG Maker XP game: still mkxp.
        rgss = self.home / "Games/Rgss"
        rgss.mkdir(parents=True)
        (rgss / "Game.ini").write_text("[Game]\nLibrary=RGSS104E.dll\n")
        self.elf(rgss / "mkxp-z.x86_64")
        self.assertEqual(self.library.describe(rgss, "t")["engine"], "mkxp")
        # A Windows game shipping a Linux server: still Proton.
        windows = self.home / "Games/Windows"
        windows.mkdir()
        (windows / "Game.exe").write_bytes(b"MZ")
        self.elf(windows / "Server.x86_64")
        self.assertEqual(self.library.describe(windows, "t")["engine"], "proton")
        # The same game's Linux build beside its Windows one: native.
        self.elf(windows / "Game.x86_64")
        self.assertEqual(self.library.describe(windows, "t")["engine"], "native")
        self.assertEqual(self.native_binaries(windows), ["Game.x86_64"])
        # A .NET launcher that runs a Windows helper through Wine itself: native.
        launcher = self.home / "Games/Launcher"
        launcher.mkdir()
        (launcher / "Helper.exe").write_bytes(b"MZ")
        self.elf(launcher / "Launcher")
        self.assertEqual(self.library.describe(launcher, "t")["engine"], "proton")
        (launcher / "Launcher.runtimeconfig.json").write_text(
            '{"runtimeOptions": {"framework": {"name": "Microsoft.NETCore.App"}}}')
        self.assertEqual(self.library.describe(launcher, "t")["engine"], "native")
        self.assertEqual(self.native_binaries(launcher), ["Launcher"])

    def test_native_binaries_skip_other_architectures_and_helpers_and_rank_the_game_first(self):
        game = self.home / "Games/Foo"
        game.mkdir(parents=True)
        other = 183 if os.uname().machine == "x86_64" else 62
        self.elf(game / "Foo.arm64", machine=other)
        self.elf(game / "createdump", size=4096)
        self.elf(game / "chrome_crashpad_handler")
        self.elf(game / "Foo_s.debug")
        self.elf(game / "Bigger", size=8192)
        self.elf(game / "Foo.x86_64")
        self.assertEqual(self.native_binaries(game), ["Foo.x86_64", "Bigger"])
        # Helpers alone, or another machine's program, are no native game.
        helpers = self.home / "Games/Helpers"
        helpers.mkdir()
        self.elf(helpers / "createdump")
        self.elf(helpers / "Game.arm64", machine=other)
        self.assertEqual(self.native_binaries(helpers), [])
        self.assertEqual(self.library.describe(helpers, "t")["engine"], "")
        if os.uname().machine == "x86_64":
            # 32-bit x86 only where nothing 64-bit is there.
            self.elf(helpers / "Game.x86", machine=3)
            self.assertEqual(self.native_binaries(helpers), ["Game.x86"])
            self.assertEqual(self.native_binaries(game), ["Foo.x86_64", "Bigger"])

    def test_refresh_batches_proton_and_reuses_only_unchanged_descriptions(self):
        games = []
        for name in ("first", "second"):
            game = self.home / name
            games.append(game)
            game.mkdir()
            (game / "Game.exe").write_bytes(b"MZ")
            (self.library.capture(name) / "compat/pfx").mkdir(parents=True)
            self.library.save_entry(dict(name=name, title=name, kind="existing",
                                         selection=str(game), directory=str(game), engine="proton"))
        with patch.object(self.library, "_describe_batch", wraps=self.library._describe_batch) as batch:
            self.library.refresh()
            batch.assert_called_once_with([(str(game), game.name) for game in games])

        # Even another manager process reads the cache from the captures.
        other = core.Library(self.library.backend, ROOT, self.library.launcher, home=self.home)
        with patch.object(other, "_describe_batch", wraps=other._describe_batch) as batch:
            other.refresh()
            batch.assert_not_called()
            (games[0] / "Game.exe").touch()
            other.refresh()
            batch.assert_called_once_with([(str(games[0]), "first")])
            batch.reset_mock()
            (games[1] / "www").mkdir()
            (games[1] / "www/index.html").touch()
            other.refresh()
            batch.assert_called_once_with([(str(games[1]), "second")])
            self.assertEqual(other.entry("second")["engine"], "nwjs")

    def test_runtime_batch_rechecks_installed_engine_and_manual_rescan(self):
        data = self.home / "data"
        runtime = data / "kirikiri/krkrsdl3"
        for name in ("one", "two"):
            game = self.home / name
            game.mkdir()
            (game / "startup.tjs").write_text("// start")
            (game / "Game.exe").write_bytes(b"MZ")
            self.library.capture(name).mkdir(parents=True)
            self.library.save_entry(dict(name=name, title=name, kind="existing",
                                         selection=str(game), directory=str(game), engine="proton"))
        with patch.dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(data),
                        KRKRSDL3="", PATH="/usr/bin:/bin"), \
                patch.object(self.library, "_describe_batch", wraps=self.library._describe_batch) as batch:
            def check(engine, calls, rescan=False):
                entries = self.library.entries(rescan=rescan)
                self.assertEqual(self.library.runtimes(entries), [self.library.RUNTIMES[engine]] * 2)
                self.assertEqual(batch.call_count, calls)

            check("proton", 1)
            check("proton", 1)
            check("proton", 2, rescan=True)
            runtime.parent.mkdir(parents=True)
            runtime.touch(mode=0o755)
            check("kiri", 3)
            check("kiri", 3)
            runtime.unlink()
            check("proton", 4)

    def test_describe_batch_isolates_failures_in_one_bash_call(self):
        # A stub sandbox-game-lib: *bad* selections fail in game_engine,
        # after it tries to read stdin -- which must not take the next pair.
        helpers = self.home / "helpers"
        helpers.mkdir()
        (helpers / "sandbox-game-lib").write_text(r'''
printf 'sourced\n' >> "$DESCRIBE_MARKER"
resolve_selection() {
    R_GAMEDIR="$1"
}
game_engine() {
    IFS= read -r -d '' stolen || true
    case "$1" in
        *bad*) return 1 ;;
        *) R_ENGINE=fake ;;
    esac
}
renpy_without_wayland() {
    case "$1" in
        *renpy*) return 0 ;;
        *) return 1 ;;
    esac
}
godot_without_wayland() { return 1; }
is_dotnet() {
    case "$1" in
        *dotnet*) return 0 ;;
        *) return 1 ;;
    esac
}
has_windows_exe() {
    case "$1" in
        *windows*) return 0 ;;
        *) return 1 ;;
    esac
}
''')
        marker = self.home / "sourced"
        library = core.Library(repo_path("sandbox-game"), helpers, repo_path("Sandbox game"),
                               home=self.home, config=self.home / "config", data=self.home / "data")
        pairs = [("/games/renpy dotnet windows", "good"), ("/games/bad", "bad"),
                 ("/games/plain", "plain")]
        with patch.dict(os.environ, {"DESCRIBE_MARKER": str(marker)}), \
                patch.object(core.subprocess, "run", wraps=core.subprocess.run) as run:
            self.assertEqual(library._describe_batch([]), [])
            result = library._describe_batch(pairs)
        self.assertEqual(result, [
            dict(directory="/games/renpy dotnet windows", engine="fake", renpy_x11=True,
                 dotnet=True, can_proton=True),
            None,
            dict(directory="/games/plain", engine="fake", renpy_x11=False,
                 dotnet=False, can_proton=False)])
        run.assert_called_once()
        self.assertEqual(run.call_args.kwargs["timeout"], 20 * len(pairs))
        self.assertEqual(marker.read_text(), "sourced\n")

    def test_describe_raises_called_process_error_when_batch_fails(self):
        selection = self.home / "Games/Game"
        info = dict(directory=str(selection), engine="native", renpy_x11=False,
                    dotnet=False, can_proton=False)
        with patch.object(self.library, "_describe_batch", return_value=[info]) as batch:
            self.assertEqual(self.library.describe(selection, "game"), info)
        batch.assert_called_once_with([(str(selection), "game")])
        with patch.object(self.library, "_describe_batch", return_value=[None]):
            with self.assertRaises(subprocess.CalledProcessError):
                self.library.describe(selection, "game")

    def test_describe_batch_preserves_odd_paths(self):
        games = [self.native_game(self.home / "Games" / name) for name in (
            "Odd $Game `tick` 'single' \"double\" \\back %s",
            "Line\nBreak\tTab",
            "-Dash Game",
            "Trailing ",
        )]
        bad_bytes = Path(os.fsdecode(os.path.join(
            os.fsencode(self.home / "Games"), b"Bad \xff\xfe Name")))
        games.append(self.native_game(bad_bytes))
        windows = self.home / "Games" / "Windows $offer\nLine"
        windows.mkdir(parents=True)
        (windows / "Game.exe").write_bytes(b"MZ")
        pairs = [(str(game), "game") for game in games]
        pairs.append((str(games[2] / "play.sh"), "launcher"))
        pairs.append((str(windows / "Game.exe"), "windows"))
        expected = [dict(directory=str(game), engine="native", renpy_x11=False,
                         dotnet=False, can_proton=False) for game in games]
        expected.append(dict(directory=str(games[2]), engine="native", renpy_x11=False,
                             dotnet=False, can_proton=False))
        expected.append(dict(directory=str(windows), engine="proton", renpy_x11=False,
                             dotnet=False, can_proton=True))
        result = self.library._describe_batch(pairs)
        self.assertEqual(result, expected)
        self.assertEqual(self.library.describe(bad_bytes, "game"), result[len(games) - 1])

    def test_parallel_descriptions_overlap_and_preserve_order(self):
        pairs = [(f"/games/{i}", f"game{i}") for i in range(9)]
        barrier = threading.Barrier(4)

        def fake(chunk):
            barrier.wait(timeout=5)  # all four calls must overlap
            return [dict(directory=selection, engine=name) for selection, name in chunk]

        with patch.object(self.library, "_describe_batch", side_effect=fake) as batch:
            result = self.library.descriptions(pairs)
        self.assertEqual(sorted(len(call.args[0]) for call in batch.call_args_list), [2, 2, 2, 3])
        self.assertEqual([(info["directory"], info["engine"]) for info in result], pairs)

    def test_parallel_descriptions_failed_chunk_keeps_other_chunks(self):
        pairs = [(f"/games/{i}", f"game{i}") for i in range(8)]

        def fake(chunk):
            if pairs[3] in chunk:
                raise subprocess.TimeoutExpired("describe", 40)
            return [None if name == "game0" else dict(directory=selection, engine=name)
                    for selection, name in chunk]

        with patch.object(self.library, "detection_files", side_effect=OSError("no fingerprint")), \
                patch.object(self.library, "_describe_batch", side_effect=fake):
            result = self.library.descriptions(pairs)
        self.assertEqual([info and info["engine"] for info in result],
                         [None, "game1", None, None, "game4", "game5", "game6", "game7"])

    def test_settings_keep_unknown_keys_and_defaults_separate(self):
        entry = self.library.create("game")
        name = entry["name"]
        self.library.update_settings(name, {"net": "1", "env": "A=default", "casefold": "0"}, defaults=True)
        self.library.update_settings(name, {"custom_option": "keep", "net": "0"})
        self.library.save_preferences(name, {"scope": "game", "mangohud": "1"})
        saved = core.read_settings(self.library.config / "games" / name)
        self.assertEqual(saved["custom_option"], "keep")
        self.assertNotIn("casefold", saved)
        self.assertNotIn("env", saved)
        self.assertEqual(self.library.settings(name)["env"], "A=default")
        self.library.save_preferences(name, {"scope": "all", "net": "1"})
        self.assertEqual(self.library.settings(name)["net"], "0")
        self.library.save_preferences(name, {"scope": "clear"})
        self.assertEqual(self.library.settings(name)["net"], "1")

    def test_nwjs_versions_are_listed_newest_first(self):
        builds = self.home / ".local" / "share" / "nwjs"
        for version in ("0.40.0", "0.50.0"):
            build = builds / f"nwjs-v{version}-linux-x64"
            build.mkdir(parents=True)
            (build / "nw").write_text("#!/bin/sh\n")
            (build / "nw").chmod(0o755)
        with patch.dict(os.environ, {"HOME": str(self.home)}):
            self.assertEqual(self.library.nwjs_versions(), ["0.50.0", "0.40.0"])

    def test_nwjs_setting_saves_for_its_game(self):
        entry = self.library.create("game")
        self.library.save_preferences(entry["name"], {"scope": "game", "nwjs": "0.40.0"})
        self.assertEqual(self.library.scope_settings(entry["name"])["nwjs"], "0.40.0")

    def test_kawariki_setting_saves_for_its_game(self):
        entry = self.library.create("game")
        self.library.save_preferences(entry["name"], {"scope": "game", "kawariki": "0"})
        self.assertEqual(self.library.scope_settings(entry["name"])["kawariki"], "0")

    def test_different_games_with_the_same_folder_name_get_separate_sandboxes(self):
        entries = []
        for parent in ("one", "two"):
            game = self.home / parent / "Same name"
            game.mkdir(parents=True)
            (game / "play.sh").write_text("#!/bin/sh\n")
            entries.append(self.library.add_existing(game))
        self.assertNotEqual(entries[0]["name"], entries[1]["name"])
        self.assertEqual(len(self.library.entries()), 2)

    def test_display_edits_preserve_other_gamescope_options(self):
        entry = self.library.create("game")
        self.library.update_settings(entry["name"], {"gamescope_args": "--adaptive-sync -r 60 -W 100 -H 100"})
        self.library.save_preferences(entry["name"], {"scope": "game", "gamescope_resolution": "1920x1080",
                                                     "gamescope_fullscreen": "1"})
        value = self.library.settings(entry["name"])["gamescope_args"]
        self.assertEqual(value, "-W 1920 -H 1080 -f --adaptive-sync -r 60")

    def test_default_choices_remove_their_keys_from_the_saved_file(self):
        entry = self.library.create("game")
        name = entry["name"]
        self.library.update_settings(name, {"wayland": "1", "wayland_x11": "1", "gamescope": "0", "host_x11": "0",
                                            "proton": "GE-Test", "webgl": "vulkan", "custom": "kept"})
        self.library.update_settings(name, {"proton": "GE-Other"}, defaults=True)
        self.library.save_preferences(name, {"scope": "game", "inherit": "display,proton", "webgl": "auto"})
        own = self.library.scope_settings(name)
        self.assertTrue({"wayland", "wayland_x11", "gamescope", "host_x11", "proton"}.isdisjoint(own))
        self.assertEqual((own["webgl"], own["custom"]), ("auto", "kept"))
        self.assertEqual(self.library.settings(name)["proton"], "GE-Other")
        # For the defaults, Default goes back to the built-in value.
        self.library.save_preferences(None, {"scope": "all", "inherit": "proton"})
        self.assertNotIn("proton", self.library.scope_settings(None, defaults=True))
        with self.assertRaises(ValueError):
            self.library.save_preferences(name, {"scope": "game", "inherit": "net"})

    def test_default_resolution_keeps_only_what_differs_from_the_defaults(self):
        entry = self.library.create("game")
        name = entry["name"]
        self.library.update_settings(name, {"gamescope_args": "-W 1280 -H 720"}, defaults=True)
        self.library.update_settings(name, {"gamescope_args": "-W 1920 -H 1080"})
        result = {"scope": "game", "inherit": "resolution",
                  "gamescope_resolution": "1280x720", "gamescope_fullscreen": "0"}
        self.library.save_preferences(name, result)
        self.assertNotIn("gamescope_args", self.library.scope_settings(name))
        self.library.save_preferences(name, dict(result, gamescope_fullscreen="1"))
        self.assertEqual(self.library.scope_settings(name)["gamescope_args"], "-W 1280 -H 720 -f")

    def test_split_display_flags_preserve_executable_names_with_spaces(self):
        entry = self.library.create("game")
        self.library.update_settings(entry["name"], {"wayland": "1", "wayland_x11": "1",
            "x11_exe": "Vendor Launcher.exe", "gamescope_args": "-W 1920 -H 1080"})
        flags = self.library.flags(entry)
        self.assertIn("--wayland-x11", flags)
        self.assertIn("--x11-exe=Vendor Launcher.exe", flags)
        self.assertIn("--gamescope=-W 1920 -H 1080", flags)
        self.assertNotIn("--wayland", flags)
        self.library.update_settings(entry["name"], {"wayland": "0"})
        self.assertNotIn("--wayland-x11", self.library.flags(entry))

    def pref_flags(self, entry, proton):
        result = self.library.shared(entry["name"], f'GAMEDIR="$1" APPDIR="" PROTON={proton} MKXP=0 PGMMV=0 '
                                     'ALLOW_MANGOHUD=1\npref_flags\nprintf "%s\\0" "${FLAG[@]}"\n',
                                     entry["directory"])
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.split("\0")[:-1]

    def test_hdr_preference_is_saved_and_skipped_on_host_x11(self):
        entry = self.library.create("game")
        self.library.save_preferences(entry["name"], {"scope": "game", "hdr": "1"})
        self.assertEqual(core.read_settings(self.library.config / "games" / entry["name"])["hdr"], "1")
        self.assertIn("--hdr", self.pref_flags(entry, 1))
        self.assertIn("--hdr", self.pref_flags(entry, 0))
        # X11 has no HDR; sandbox-game would only drop it with a note.
        self.library.update_settings(entry["name"], {"host_x11": "1"})
        self.assertNotIn("--hdr", self.pref_flags(entry, 1))
        self.library.update_settings(entry["name"], {"host_x11": "0", "hdr": "0"})
        self.assertNotIn("--hdr", self.pref_flags(entry, 1))

    def test_virtual_gpu_preference_is_saved_and_kept_on_host_x11(self):
        entry = self.library.create("game")
        self.library.save_preferences(entry["name"], {"scope": "game", "virtual_gpu": "1"})
        self.assertEqual(core.read_settings(self.library.config / "games" / entry["name"])["virtual_gpu"], "1")
        self.assertIn("--virtual-gpu", self.pref_flags(entry, 1))
        self.assertIn("--virtual-gpu", self.pref_flags(entry, 0))
        # Unlike HDR, not dropped: sandbox-game refuses the pair rather than
        # hand the GPU to a game that was to be kept from it.
        self.library.update_settings(entry["name"], {"host_x11": "1"})
        self.assertIn("--virtual-gpu", self.pref_flags(entry, 1))
        self.library.update_settings(entry["name"], {"host_x11": "0", "virtual_gpu": "0"})
        self.assertNotIn("--virtual-gpu", self.pref_flags(entry, 1))

    def test_gpu_dri3_preference_is_saved_and_overrides_the_environment(self):
        name = self.library.create("game")["name"]
        def effective():
            result = self.library.shared(name, 'security_prefs || exit\nprintf %s "${SANDBOX_GPU_DRI3-unset}"\n')
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout
        with patch.dict(os.environ, {"SANDBOX_GPU_DRI3": "1"}):
            self.assertEqual(effective(), "1")
            self.library.save_preferences(name, {"scope": "game", "gpu_dri3": "0"})
            self.assertEqual(effective(), "0")
        self.library.save_preferences(name, {"scope": "all", "gpu_dri3": "1"})
        self.assertEqual(effective(), "0")
        # A save that does not show the switch keeps it.
        self.library.save_preferences(name, {"scope": "game", "net": "1"})
        self.assertEqual(self.library.scope_settings(name)["gpu_dri3"], "0")
        with self.assertRaises(ValueError):
            self.library.save_preferences(name, {"scope": "game", "gpu_dri3": "yes"})

    def test_primary_monitor_reaches_only_wines_wayland_driver(self):
        entry = self.library.create("game")
        name, variable = entry["name"], "--env=WAYLANDDRV_PRIMARY_MONITOR="
        def monitors(proton=1):
            return [flag[len(variable):] for flag in self.pref_flags(entry, proton) if flag.startswith(variable)]
        self.library.save_preferences(name, {"scope": "all", "primary_monitor": "DP-1"})
        self.library.update_settings(name, {"wayland": "1"})
        self.assertEqual(monitors(), ["DP-1"])
        self.assertEqual(monitors(proton=0), [])
        # The last one counts: the window's choice, over a variable by hand.
        self.library.update_settings(name, {"env": "WAYLANDDRV_PRIMARY_MONITOR=HDMI-1"})
        self.assertEqual(monitors(), ["HDMI-1", "DP-1"])
        # Automatic in the game's own file turns the defaults' choice off.
        self.library.save_preferences(name, {"scope": "game", "primary_monitor": ""})
        self.assertEqual(self.library.scope_settings(name)["primary_monitor"], "")
        self.assertEqual(monitors(), ["HDMI-1"])
        self.library.save_preferences(name, {"scope": "game", "inherit": "primary_monitor"})
        self.assertNotIn("primary_monitor", self.library.scope_settings(name))
        self.assertEqual(monitors(), ["HDMI-1", "DP-1"])
        self.library.save_preferences(name, {"scope": "game", "wayland": "1", "wayland_x11": "1"})
        self.assertEqual(monitors(), ["HDMI-1", "DP-1"])
        self.library.save_preferences(name, {"scope": "game", "wayland": "0"})
        self.assertEqual(monitors(), ["HDMI-1"])
        with self.assertRaises(ValueError):
            self.library.save_preferences(name, {"scope": "game", "primary_monitor": "DP-1 --net"})
        # By hand, a name that is none passes nothing on.
        self.library.update_settings(name, {"wayland": "1", "primary_monitor": "DP-1 --net"})
        self.assertEqual(monitors(), ["HDMI-1"])

    def test_isolation_microvm_overrides_legacy_default_virtual_gpu(self):
        entry = self.library.create("game")
        self.library.update_settings(entry["name"], {"virtual_gpu": "1"}, defaults=True)
        self.library.save_preferences(entry["name"], {
            "scope": "game", "isolation": "microvm", "vm_memory": "12G", "vm_cpus": "6",
        })
        saved = core.read_settings(self.library.config / "games" / entry["name"])
        self.assertEqual(saved["isolation"], "microvm")
        self.assertEqual(saved["vm_memory"], "12G")
        self.assertEqual(saved["vm_cpus"], "6")
        self.assertNotIn("virtual_gpu", saved)
        merged = self.library.settings(entry["name"])
        self.assertEqual(merged["isolation"], "microvm")
        self.assertNotIn("virtual_gpu", merged)
        flags = self.pref_flags(entry, 1)
        self.assertIn("--microvm", flags)
        self.assertIn("--vm-memory=12G", flags)
        self.assertIn("--vm-cpus=6", flags)
        self.assertNotIn("--virtual-gpu", flags)

    def test_split_display_in_the_defaults_leaves_a_game_with_its_own_display(self):
        entry = self.library.create("game")
        self.library.update_settings(entry["name"], {"wayland": "1", "wayland_x11": "1", "gamescope": "1",
                                                     "gamescope_args": "-W 1920 -H 1080"}, defaults=True)
        # Saved before split display existed: its own file chose plain Wayland.
        (self.library.config / "games" / entry["name"]).write_text("wayland=1\ngamescope=0\n")
        flags = self.pref_flags(entry, 1)
        self.assertIn("--wayland", flags)
        self.assertNotIn("--wayland-x11", flags)
        self.assertFalse([f for f in flags if f.startswith("--gamescope")])
        self.assertNotIn("wayland_x11", self.library.settings(entry["name"]))
        # A game file saying nothing about its display takes split display.
        (self.library.config / "games" / entry["name"]).write_text("net=1\n")
        self.assertIn("--wayland-x11", self.pref_flags(entry, 1))
        self.assertEqual(self.library.settings(entry["name"])["wayland_x11"], "1")

    def test_split_display_is_plain_wayland_for_other_engines(self):
        entry = self.library.create("game")
        (self.library.config / "games" / entry["name"]).write_text(
            "wayland=1\nwayland_x11=1\ngamescope=1\ngamescope_args=-W 1920 -H 1080\n")
        flags = self.pref_flags(entry, 0)
        self.assertIn("--wayland", flags)
        self.assertNotIn("--wayland-x11", flags)
        self.assertFalse([f for f in flags if f.startswith("--gamescope")])

    def test_split_display_keeps_gamescope_arguments_without_gamescope_key(self):
        entry = self.library.create("game")
        (self.library.config / "games" / entry["name"]).write_text(
            "wayland=1\nwayland_x11=1\ngamescope_args=-W 1920 -H 1080\n")
        flags = self.pref_flags(entry, 1)
        self.assertIn("--wayland-x11", flags)
        self.assertIn("--gamescope=-W 1920 -H 1080", flags)

    def test_satellite_split_display_ignores_saved_gamescope_arguments(self):
        entry = self.library.create("game")
        self.library.update_settings(entry["name"], {"wayland": "1", "wayland_x11": "1"})
        self.library.update_settings(entry["name"], {
            "wayland": "1", "wayland_x11": "1", "x11_backend": "satellite",
            "gamescope_args": "-W 1920 -H 1080 -f"}, defaults=True)
        flags = self.pref_flags(entry, 1)
        self.assertIn("--wayland-x11", flags)
        self.assertIn("--x11-backend=satellite", flags)
        self.assertFalse([f for f in flags if f.startswith("--gamescope")])
        self.library.save_preferences(entry["name"], {
            "scope": "game", "wayland": "1", "wayland_x11": "1", "x11_backend": "gamescope"})
        self.assertIn("--x11-backend=gamescope", self.pref_flags(entry, 1))
        self.assertIn("--gamescope=-W 1920 -H 1080 -f", self.pref_flags(entry, 1))
        native = self.pref_flags(entry, 0)
        self.assertIn("--wayland", native)
        self.assertFalse([f for f in native if f.startswith("--x11-backend")])

    def test_program_selection_refuses_traversal_external_links_and_missing_files(self):
        entry = self.library.create("game")
        game = Path(entry["directory"])
        secret = self.home / "private.exe"
        secret.write_text("private")
        (game / "external.exe").symlink_to(secret)
        for target in ("/etc/passwd", "/game/../private.exe", "/game/external.exe",
                       "/compat/pfx/drive_c/../../private.exe", "/game/missing.exe"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.library.program_host(entry, target)
        self.assertEqual(self.library.programs(entry), [])

    def test_an_entry_without_a_directory_never_scans_the_current_folder(self):
        capture = self.library.root / "empty"
        (capture / "overlay/rw").mkdir(parents=True)
        self.library.save_entry(dict(name="empty", title="Empty", kind="existing",
                                     selection="", directory="", program="", arguments=""))
        current = self.home / "current"
        current.mkdir()
        (current / "play.exe").write_text("game")
        previous = os.getcwd()
        os.chdir(current)
        self.addCleanup(os.chdir, previous)
        entry = self.library.entry("empty")
        self.assertEqual(self.library.programs(entry), [])
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/play.exe")

    def test_dangling_upper_layer_link_hides_the_original_program(self):
        entry = self.library.create("game")
        lower = Path(entry["directory"]) / "play.exe"
        lower.write_text("original")
        upper = self.library.upper_layer(entry["name"]) / "play.exe"
        upper.parent.mkdir(parents=True)
        upper.symlink_to(self.home / "missing.exe")
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/play.exe")
        self.assertEqual(self.library.programs(entry), [])

    def test_fuse_overlayfs_whiteout_hides_the_deleted_program(self):
        entry = self.library.create("game")
        lower = Path(entry["directory"]) / "play.exe"
        lower.write_text("original")
        upper = self.library.upper_layer(entry["name"]) / ".wh.play.exe"
        upper.parent.mkdir(parents=True)
        upper.write_text("")
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/play.exe")
        self.assertEqual(self.library.programs(entry), [])

    def test_fuse_overlayfs_opaque_folder_hides_the_lower_programs(self):
        entry = self.library.create("game")
        sub = Path(entry["directory"]) / "sub"
        sub.mkdir()
        (sub / "play.exe").write_text("original")
        upper = self.library.upper_layer(entry["name"]) / "sub"
        upper.mkdir(parents=True)
        (upper / ".wh..wh..opq").write_text("")
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/sub/play.exe")
        self.assertEqual(self.library.programs(entry), [])

    def test_fuse_overlayfs_whiteout_of_a_folder_hides_the_program_below_it(self):
        entry = self.library.create("game")
        sub = Path(entry["directory"]) / "sub"
        sub.mkdir()
        (sub / "play.exe").write_text("original")
        upper = self.library.upper_layer(entry["name"]) / ".wh.sub"
        upper.parent.mkdir(parents=True)
        upper.write_text("")
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/sub/play.exe")
        self.assertEqual(self.library.programs(entry), [])

    def test_an_unreadable_upper_folder_hides_its_programs_without_a_traceback(self):
        entry = self.library.create("game")
        sub = Path(entry["directory"]) / "sub"
        sub.mkdir()
        (sub / "play.exe").write_text("original")
        upper = self.library.upper_layer(entry["name"]) / "sub"
        upper.mkdir(parents=True)
        upper.chmod(0)
        self.addCleanup(upper.chmod, 0o700)
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/sub/play.exe")
        self.assertEqual(self.library.programs(entry), [])

    def test_upper_layer_link_on_the_way_hides_the_original_program(self):
        entry = self.library.create("game")
        lower = Path(entry["directory"]) / "sub"
        lower.mkdir()
        (lower / "play.exe").write_text("original")
        upper = self.library.upper_layer(entry["name"]) / "sub"
        upper.parent.mkdir(parents=True)
        upper.symlink_to(self.home / "missing")
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/game/sub/play.exe")
        self.assertEqual(self.library.programs(entry), [])

    def test_upper_layer_program_overrides_the_original(self):
        entry = self.library.create("game")
        lower = Path(entry["directory"]) / "play.exe"
        lower.write_text("original")
        upper = self.library.capture(entry["name"]) / "overlay/rw/play.exe"
        upper.parent.mkdir(parents=True)
        upper.write_text("update")
        self.assertEqual(self.library.program_host(entry, "/game/play.exe"), upper)
        self.assertEqual(self.library.programs(entry), [("/game/play.exe", "play.exe")])

    def test_a_capture_not_moved_yet_still_reads_its_old_upper_layer(self):
        entry = self.library.create("game")
        lower = Path(entry["directory"]) / "play.exe"
        lower.write_text("original")
        upper = self.library.capture(entry["name"]) / "rw/play.exe"
        upper.parent.mkdir()
        upper.write_text("update")
        self.assertEqual(self.library.program_host(entry, "/game/play.exe"), upper)
        self.assertEqual(self.library.programs(entry), [("/game/play.exe", "play.exe")])

    def test_prefix_links_do_not_make_the_manager_scan_the_host_home(self):
        entry = self.library.create("game")
        external = self.home / "outside"
        (external / "drive_c").mkdir(parents=True)
        (external / "drive_c/private.exe").write_text("host file")
        compat = self.library.capture(entry["name"]) / "compat"
        compat.mkdir()
        (compat / "pfx").symlink_to(external, target_is_directory=True)
        self.assertEqual(self.library.programs(entry), [])
        with self.assertRaises(ValueError):
            self.library.program_host(entry, "/compat/pfx/drive_c/private.exe")

    def test_running_sandbox_cannot_be_started_a_second_time(self):
        entry = self.library.create("game")
        with patch.object(self.library, "running", return_value={entry["name"]}), \
                patch("subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "running"):
                self.library.start(entry)
            popen.assert_not_called()

    def test_names_and_settings_cannot_escape_their_files(self):
        for name in ("..", ".", "../other", "/other", "game\nother", "-game"):
            with self.assertRaises(ValueError):
                self.library.capture(name)
        entry = self.library.create("game")
        for changes in ({"net": "1\nenv=bad"}, {"../other": "value"}):
            with self.assertRaises(ValueError):
                self.library.update_settings(entry["name"], changes)
        (self.library.root / "linked").symlink_to(self.home, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.library.capture("linked")
        self.assertEqual(len(self.library.entries()), 1)

    def test_default_settings_need_no_sandbox_name(self):
        self.library.update_settings(None, {"net": "0"}, defaults=True)
        self.assertEqual(self.library.scope_settings("unused", True)["net"], "0")
        self.library.update_settings("", {"net": "1"}, defaults=True)
        self.assertEqual(self.library.scope_settings("unused", True)["net"], "1")

    def test_x11_display_keeps_its_gamescope_resolution_and_fullscreen(self):
        entry = self.library.create("game")
        # What the preferences window returns for "X11, in gamescope".
        self.library.save_preferences(entry["name"], {
            "scope": "game", "wayland": "0", "gamescope": "0", "host_x11": "0",
            "net": "0", "gamescope_resolution": "1920x1080", "gamescope_fullscreen": "1"})
        self.assertIn("--gamescope=-W 1920 -H 1080 -f", self.library.flags(entry))
        with patch.dict(os.environ, {"PROTON_VER": "GE-Test"}):
            self.assertIn("--proton=GE-Test", self.library.flags(entry))

    def test_manager_and_file_manager_launcher_pass_the_same_options(self):
        config = self.home / ".config/sandbox-game"
        library = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"), home=self.home, config=config)
        game = self.home / "Games/Windows Game"
        game.mkdir(parents=True)
        (game / "Game.exe").write_text("game")
        entry = library.add_existing(game / "Game.exe")
        (config / "games").mkdir(parents=True, exist_ok=True)
        (config / "defaults").write_text("env=DXVK_HUD=1\nmangohud=1\n")
        (config / "games" / entry["name"]).write_text(
            "gamescope=0\nwayland=0\ngamescope_args=-W 1280 -H 720 -f\nnet=1\nlan_allow=10.0.0.5\n"
            "private_hosts=1\nhosts=10.0.0.5 a.example, 10.0.0.6 b.example\nproton=GE-Test\nmod_loaders=1\n"
            "steam=1\nhide_tray=1\ngamescope_frames=1\nmac_vendor=1\n")
        recorded = self.home / "recorded"
        stub = self.home / "sandbox-game"
        stub.write_text(f'#!/bin/sh\n[ "$1" = --print-name ] && exec "{repo_path("sandbox-game")}" "$@"\n'
                        f'printf "%s\\n" "$@" > "{recorded}"\n')
        stub.chmod(0o755)
        (self.home / ".local/lib/sandbox-game").mkdir(parents=True)
        (self.home / ".local/lib/sandbox-game/sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        env = {**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
               "SANDBOX_BACKEND": str(stub), "SANDBOX_GAME_NAME": entry["name"],
               "NAUTILUS_SCRIPT_SELECTED_FILE_PATHS": str(game / "Game.exe"), "PATH": "/usr/bin:/bin"}
        env.pop("PROTON_VER", None)
        result = subprocess.run([str(repo_path("Sandbox game"))], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        launched = recorded.read_text().splitlines()
        self.assertEqual(launched[-2:], [str(game), "/game/Game.exe"])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PROTON_VER", None)
            flags = library.flags(entry)
        self.assertEqual(sorted(launched[:-2]), sorted(flags[1:]))
        self.assertIn("--gamescope=-W 1280 -H 720 -f", flags)
        self.assertIn("--steam", flags)
        self.assertIn("--hide-tray", flags)
        self.assertIn("--gamescope-frames", flags)
        self.assertIn("--mac-vendor", flags)
        # The launcher's log is the one the manager shows.
        self.assertTrue(library.log_path(entry["name"]).exists())
        self.assertEqual(library.log_path(entry["name"]).parent, library.capture(entry["name"]))
        self.assertFalse((self.home / "game-sandboxes/Windows Game-lastrun.log").exists())

    def test_starting_through_the_file_manager_launcher_keeps_its_log(self):
        game = self.home / "My Game"
        game.mkdir()
        (game / "play.sh").write_text("#!/bin/sh\n")
        entry = self.library.add_existing(game)
        self.library.log_path(entry["name"]).write_text("previous run")
        with patch.object(self.library, "running", return_value=set()), \
                patch.object(self.library, "describe", return_value={"engine": "native"}), \
                patch("subprocess.Popen") as popen:
            self.library.start(entry)
        popen.assert_called_once()
        self.assertEqual(self.library.log_path(entry["name"]).read_text(), "previous run")

    def shortcut_library(self):
        desktop = self.home / "Desktop"
        desktop.mkdir(exist_ok=True)
        backend = self.home / "odd $dir \\ 100%" / "sandbox-game"
        backend.parent.mkdir()
        backend.write_text("#!/bin/sh\nexit 0\n")
        backend.chmod(0o755)
        return core.Library(backend, ROOT, repo_path("Sandbox game"), home=self.home,
                            config=self.home / "config", data=self.home / "data", desktop=desktop)

    def test_shortcuts_start_the_game_through_the_manager_and_follow_its_name(self):
        library = self.shortcut_library()
        entry = library.create("Game name")
        name = entry["name"]
        self.assertEqual(library.shortcuts(name), {"menu": False, "desktop": False})
        icon = library.capture(name) / "icons/abc.png"
        library.set_shortcut(name, "menu", True, icon)
        library.set_shortcut(name, "desktop", True)
        self.assertEqual(library.shortcuts(name), {"menu": True, "desktop": True})
        menu = self.home / f"data/applications/sandbox-game-{name}.desktop"
        desktop = self.home / f"Desktop/sandbox-game-{name}.desktop"
        lines = menu.read_text().splitlines()
        self.assertIn("Name=Game name", lines)
        self.assertIn(f"Icon={icon}", lines)
        # Quoted for Exec, then escaped once more as a desktop entry string.
        manager = library.backend.with_name("sandbox-manager")
        self.assertIn('Exec="' + str(manager.parent).replace("\\", "\\\\\\\\").replace("$", "\\\\$")
                      .replace("%", "%%") + f'/sandbox-manager" --launch {name}', lines)
        self.assertEqual(menu.stat().st_mode & 0o777, 0o644)
        # Desktops start only executable launchers placed there.
        self.assertEqual(desktop.stat().st_mode & 0o777, 0o755)
        self.assertIn("Icon=applications-games", desktop.read_text().splitlines())
        renamed = library.update_entry(name, title=" Renamed\ngame", title_custom=True)
        library.refresh_shortcuts(renamed, icon)
        self.assertIn("Name=\\sRenamed\\ngame", desktop.read_text().splitlines())
        self.assertIn(f"Icon={icon}", desktop.read_text().splitlines())
        library.set_shortcut(name, "menu", False)
        self.assertEqual(library.shortcuts(name), {"menu": False, "desktop": True})
        # A removed shortcut is not brought back by a refresh: the hidden
        # taskbar entry takes its place.
        library.refresh_shortcuts(renamed, icon)
        self.assertTrue(library.hidden_entry(menu))
        self.assertEqual(library.shortcuts(name), {"menu": False, "desktop": True})
        library.operate(name, "delete")
        self.assertFalse(desktop.exists())

    def test_shortcut_refreshes_keep_what_was_added_by_hand(self):
        library = self.shortcut_library()
        entry = library.create("Game name")
        name = entry["name"]
        icon = library.capture(name) / "icons/abc.png"
        library.set_shortcut(name, "menu", True, icon)
        menu = self.home / f"data/applications/sandbox-game-{name}.desktop"
        generated = menu.read_text()
        # Proton's windows are given steam_app_NAME as their app ID.
        self.assertIn(f"StartupWMClass=steam_app_{name}\n", generated)
        # A window class, a translated name and an action, set by hand.
        menu.write_text(generated.replace(f"StartupWMClass=steam_app_{name}\n", "StartupWMClass=game.exe\n")
                        .replace("Name=Game name\n", "Name=Game name\nName[de]=Spielname\n")
                        + "\n[Desktop Action extra]\nName=Extra\nExec=true\n")
        edited = menu.read_text()
        library.refresh_shortcuts(library.entry(name), icon)
        self.assertEqual(menu.read_text(), edited)
        # Renames and new icons still reach it, with the rest left as it is.
        renamed = library.update_entry(name, title="Renamed", title_custom=True)
        newer = library.capture(name) / "icons/def.png"
        library.refresh_shortcuts(renamed, newer)
        self.assertEqual(menu.read_text(), edited.replace("Name=Game name\n", "Name=Renamed\n")
                         .replace(f"Icon={icon}\n", f"Icon={newer}\n"))
        # An icon chosen by hand stays; a missing managed key comes back.
        lines = [line for line in menu.read_text().splitlines() if not line.startswith("TryExec=")]
        menu.write_text("\n".join(line if not line.startswith("Icon=") else "Icon=my-icon"
                                  for line in lines) + "\n")
        library.refresh_shortcuts(renamed, icon)
        text = menu.read_text()
        self.assertIn("Icon=my-icon\n", text)
        self.assertIn("StartupWMClass=game.exe\n", text)
        self.assertEqual(text.count("TryExec="), 1)
        self.assertLess(text.index("TryExec="), text.index("[Desktop Action extra]"))
        self.assertEqual(text.count("StartupWMClass="), 1)
        # One made before shortcuts named the app ID gets it.
        menu.write_text(library.shortcut_text(renamed, icon).replace(f"StartupWMClass=steam_app_{name}\n", ""))
        library.refresh_shortcuts(renamed, icon)
        self.assertEqual(menu.read_text(), library.shortcut_text(renamed, icon))
        # Not a desktop entry at all any more: written afresh.
        menu.write_text("garbage\n")
        library.refresh_shortcuts(renamed, icon)
        self.assertEqual(menu.read_text(), library.shortcut_text(renamed, icon))

    def test_only_proton_games_shortcuts_name_its_app_id(self):
        library = self.library
        game = self.home / "Native Game"
        game.mkdir()
        (game / "play.sh").write_text("#!/bin/sh\n")
        native = library.add_existing(game)
        self.assertNotIn("StartupWMClass", library.shortcut_text(native))
        library.update_settings(native["name"], {"launch_with": "proton"})
        self.assertIn(f"StartupWMClass=steam_app_{native['name']}\n", library.shortcut_text(native))
        windows = self.home / "Windows Game"
        windows.mkdir()
        (windows / "Game.exe").write_text("game")
        detected = library.add_existing(windows / "Game.exe")
        self.assertIn(f"StartupWMClass=steam_app_{detected['name']}\n", library.shortcut_text(detected))

    def test_automatic_proton_shortcut_uses_detection_with_legacy_metadata(self):
        library = self.shortcut_library()
        game = self.home / "Windows Game"
        game.mkdir()
        executable = game / "Game.exe"
        executable.write_text("game")
        name = "train"
        capture = library.capture(name)
        # A capture made outside the manager has a source but no saved engine.
        core.atomic_write(capture / "source.json", json.dumps({"directory": str(game)}))
        menu = library.shortcut_path(name, "menu")
        expected = f"StartupWMClass=steam_app_{name}\n"
        for selection in (game, executable):
            with self.subTest(selection=selection.name):
                metadata = {"kind": "existing", "selection": str(selection)}
                core.atomic_write(capture / "manager.json", json.dumps(metadata))
                self.assertEqual(library.describe(selection, name)["engine"], "proton")
                library.update_settings(name, {"launch_with": "auto"})
                library.set_shortcut(name, "menu", True)
                self.assertIn(expected, menu.read_text())
                library.update_settings(name, {"launch_with": "proton"})
                library.set_shortcut(name, "menu", True)
                self.assertIn(expected, menu.read_text())
                library.update_settings(name, {"launch_with": "auto"})
                library.refresh_shortcuts(library.entry(name))
                self.assertIn(expected, menu.read_text())
                library.set_shortcut(name, "menu", False)
                library.set_shortcut(name, "menu", True)
                self.assertIn(expected, menu.read_text())
                menu.write_text(menu.read_text().replace(expected, "StartupWMClass=custom.exe\n"))
                library.refresh_shortcuts(library.entry(name))
                self.assertIn("StartupWMClass=custom.exe\n", menu.read_text())
                self.assertEqual(menu.read_text().count("StartupWMClass="), 1)
                library.set_shortcut(name, "menu", False)

    def test_saved_engines_keep_shortcuts_from_redetecting_every_time(self):
        library = self.library
        entry = library.add_existing(self.native_game(self.home / "Native Game"))
        self.assertEqual(entry["engine"], "native")
        with patch.object(library, "describe", side_effect=AssertionError("must not detect")):
            self.assertFalse(library.uses_proton(entry))
            library.set_shortcut(entry["name"], "menu", True)
        self.assertNotIn("StartupWMClass", library.shortcut_path(entry["name"], "menu").read_text())

    def test_detected_engine_is_remembered_for_later_shortcuts(self):
        library = self.shortcut_library()
        game = self.home / "Legacy Game"
        game.mkdir()
        (game / "Game.exe").write_text("game")
        capture = library.capture("legacy")
        capture.mkdir(parents=True)
        library.save_entry(dict(name="legacy", title="Legacy", kind="existing", selection=str(game),
                                directory=str(game), program="", arguments=""))
        with patch.object(library, "describe", return_value={"engine": "proton"}) as describe:
            self.assertTrue(library.uses_proton(library.entry("legacy")))
        self.assertEqual(describe.call_count, 1)
        self.assertEqual(library.entry("legacy")["engine"], "proton")
        with patch.object(library, "describe", side_effect=AssertionError("must not detect again")):
            self.assertTrue(library.uses_proton(library.entry("legacy")))

    def test_shortcuts_survive_unavailable_automatic_detection(self):
        library = self.library
        game = self.native_game(self.home / "Native Game")
        entry = library.add_existing(game)
        for error in (OSError("unavailable"), ValueError("invalid detection output"),
                      subprocess.TimeoutExpired("describe", 20),
                      subprocess.CalledProcessError(1, "describe")):
            with self.subTest(error=type(error).__name__), \
                    patch.object(library, "describe", side_effect=error):
                library.set_shortcut(entry["name"], "menu", True)
                self.assertNotIn("StartupWMClass", library.shortcut_path(entry["name"], "menu").read_text())
        shutil.rmtree(game)
        with patch.object(library, "describe", side_effect=AssertionError("missing selection")):
            library.set_shortcut(entry["name"], "menu", True)

    def test_checkout_shortcuts_point_to_existing_manager(self):
        library = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"),
                               home=self.home, config=self.home / "config", data=self.home / "data")
        entry = library.create("game")
        library.set_shortcut(entry["name"], "menu", True)
        text = library.shortcut_path(entry["name"], "menu").read_text()
        expected = repo_path("sandbox-manager")
        self.assertTrue(expected.is_file())
        self.assertIn(f"Exec={core.desktop_exec_argument(str(expected))} --launch {entry['name']}\n", text)
        self.assertIn(f"TryExec={core.desktop_string(str(expected))}\n", text)

    def test_shortcuts_quote_the_manager_only_when_they_must(self):
        # Menu editors take a quoted program for a missing one.
        library = core.Library(self.home / ".local/bin/sandbox-game", ROOT, repo_path("Sandbox game"),
                               home=self.home, config=self.home / "config", data=self.home / "data")
        entry = library.create("game")
        library.set_shortcut(entry["name"], "menu", True)
        self.assertIn(f"Exec={self.home}/.local/bin/sandbox-manager --launch {entry['name']}",
                      (self.home / f"data/applications/sandbox-game-{entry['name']}.desktop").read_text())
        self.assertEqual(core.desktop_exec_argument("/opt/a b"), '"/opt/a b"')
        self.assertEqual(core.desktop_exec_argument("/opt/100%"), "/opt/100%%")

    def test_desktop_exec_arguments_escape_control_characters(self):
        for character, escaped in (("\n", "\\n"), ("\r", "\\r"), ("\t", "\\t")):
            with self.subTest(character=repr(character)):
                argument = core.desktop_exec_argument("/opt/a" + character + "b")
                self.assertEqual(argument, '"/opt/a' + escaped + 'b"')
                self.assertNotIn(character, argument)

    def test_hidden_taskbar_entry_with_invalid_utf8_is_replaced(self):
        library = self.shortcut_library()
        entry = library.create("Train")
        path = library.taskbar_path(entry["name"])
        path.parent.mkdir(parents=True)
        path.write_bytes(b"[Desktop Entry]\nName=\xff\n" + library.HIDDEN_KEY.encode() + b"\n")
        library.refresh_shortcuts(entry)
        self.assertIn("Name=Train\n", path.read_text())
        self.assertIn(library.HIDDEN_KEY + "\n", path.read_text())

    def test_hidden_taskbar_entry_follows_library_without_visible_shortcuts(self):
        library = self.shortcut_library()
        game = self.home / "Train"
        game.mkdir()
        (game / "Train.exe").write_text("game")
        core.atomic_write(library.capture("train") / "source.json", json.dumps({"directory": str(game)}))
        entry = library.entry("train")
        icon = library.capture("train") / "icons/abc.png"
        library.refresh_shortcuts(entry, icon)
        # Directly in applications/: GNOME looks it up by its desktop file ID.
        path = self.home / "data/applications/sandbox-game-train.desktop"
        self.assertEqual(path, library.taskbar_path("train"))
        text = path.read_text()
        self.assertIn("NoDisplay=true\n", text)
        self.assertIn(library.HIDDEN_KEY + "\n", text)
        self.assertIn("StartupWMClass=steam_app_train\n", text)
        self.assertIn(f"Icon={icon}\n", text)
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)
        self.assertEqual(library.shortcuts("train"), {"menu": False, "desktop": False})
        modified = path.stat().st_mtime_ns
        library.refresh_shortcuts(entry, icon)
        self.assertEqual(path.stat().st_mtime_ns, modified)
        renamed = library.update_entry("train", title="New title", title_custom=True)
        newer = library.capture("train") / "icons/def.png"
        library.refresh_shortcuts(renamed, newer)
        self.assertIn("Name=New title\n", path.read_text())
        self.assertIn(f"Icon={newer}\n", path.read_text())
        library.operate("train", "delete")
        self.assertFalse(path.exists())

    def test_menu_shortcut_takes_precedence_over_hidden_taskbar_entry(self):
        library = self.shortcut_library()
        entry = library.create("Train")
        name = entry["name"]
        library.refresh_shortcuts(entry)
        hidden = library.taskbar_path(name)
        self.assertTrue(library.hidden_entry(hidden))
        library.set_shortcut(name, "menu", True)
        menu = library.shortcut_path(name, "menu")
        # The shortcut replaces the hidden entry in the same place.
        self.assertEqual(hidden, menu)
        self.assertFalse(library.hidden_entry(menu))
        self.assertEqual(menu.read_text(), library.shortcut_text(library.entry(name)))
        self.assertEqual(library.shortcuts(name), {"menu": True, "desktop": False})
        text = menu.read_text().replace(f"StartupWMClass=steam_app_{name}\n", "StartupWMClass=custom.exe\n")
        menu.write_text(text)
        library.refresh_shortcuts(entry)
        self.assertEqual(menu.read_text(), text)
        self.assertNotIn("NoDisplay=true", text)
        library.set_shortcut(name, "menu", False)
        self.assertTrue(library.hidden_entry(hidden))
        library.set_shortcut(name, "desktop", True)
        self.assertTrue(library.hidden_entry(hidden))
        library.set_shortcut(name, "desktop", False)
        self.assertTrue(library.hidden_entry(hidden))
        # A shortcut that only says NoDisplay is still the user's.
        library.set_shortcut(name, "menu", True)
        menu.write_text(menu.read_text() + "NoDisplay=true\n")
        library.refresh_shortcuts(entry)
        self.assertFalse(library.hidden_entry(menu))
        self.assertEqual(library.shortcuts(name), {"menu": True, "desktop": False})

    def test_hidden_taskbar_entries_move_out_of_the_old_folder(self):
        library = self.shortcut_library()
        entry = library.create("Train")
        name = entry["name"]
        legacy = library.legacy_taskbar_path(name)
        legacy.parent.mkdir(parents=True)
        legacy.write_text(library.shortcut_text(entry) + "NoDisplay=true\n")
        library.refresh_shortcuts(entry)
        self.assertFalse(legacy.exists())
        self.assertFalse((library.data / "applications/run-in-sandbox").exists())
        self.assertTrue(library.hidden_entry(library.taskbar_path(name)))
        # Also where a menu shortcut already exists, and on deletion.
        legacy.parent.mkdir(parents=True)
        legacy.write_text("old")
        library.set_shortcut(name, "menu", True)
        self.assertFalse(legacy.exists())
        self.assertFalse(library.hidden_entry(library.shortcut_path(name, "menu")))
        legacy.parent.mkdir(parents=True)
        (legacy.parent / "sandbox-game-other.desktop").write_text("other")
        legacy.write_text("old")
        library.operate(name, "delete")
        self.assertFalse(legacy.exists())
        self.assertTrue((legacy.parent / "sandbox-game-other.desktop").exists())
        self.assertFalse(library.shortcut_path(name, "menu").exists())

    def test_taskbar_class_follows_game_details_and_respects_manual_edits(self):
        library = self.library
        entry = library.add_existing(self.native_game(self.home / "Native Game"))
        name = entry["name"]
        path = library.taskbar_path(name)

        def change(value):
            library.refresh_shortcuts(library.update_entry(name, window_class=value))
            return path.read_text()

        self.assertIn("StartupWMClass=Example.Game\n", change("Example.Game"))
        _, env = library.command(library.entry(name))
        self.assertEqual(env["SANDBOX_DISPLAY_RELAY"], "keep-class")
        # Other programs of the game, and Windows games, go straight to sandbox-game.
        command, env = library.command(library.entry(name), tool="winecfg")
        self.assertEqual(command[-1], "winecfg.exe")
        self.assertEqual(env["SANDBOX_DISPLAY_RELAY"], "keep-class")
        self.assertTrue(library.hidden_entry(path))
        library.set_shortcut(name, "menu", True)
        self.assertIn("StartupWMClass=New Game\n", change("New Game"))
        self.assertNotIn("StartupWMClass", change(""))
        self.assertNotIn(library.CLASS_MARKER, path.read_text())
        text = change("Example.Game")
        path.write_text(text.replace("StartupWMClass=Example.Game", "StartupWMClass=hand-written"))
        self.assertIn("StartupWMClass=hand-written\n", change("New Game"))
        self.assertNotIn(library.CLASS_MARKER, path.read_text())
        library.set_shortcut(name, "menu", False)
        self.assertIn("StartupWMClass=New Game\n", path.read_text())
        self.assertNotIn("StartupWMClass", change(""))
        for invalid in ("Game\nExec=bad", "Game\rHidden=true", "Game\0", "Game\u2028Exec=bad"):
            with self.assertRaises(ValueError):
                change(invalid)

    def test_hidden_taskbar_entry_defaults_to_window_class_only_under_proton(self):
        # Native games get one too, for KDE, which names a sandbox's windows
        # after the entry's file; only Proton's carries the window class.
        library = self.library
        game = self.native_game(self.home / "Native Game")
        entry = library.add_existing(game)
        hidden = library.taskbar_path(entry["name"])
        library.refresh_shortcuts(entry)
        self.assertIn("NoDisplay=true\n", hidden.read_text())
        self.assertNotIn("StartupWMClass=", hidden.read_text())
        library.update_settings(entry["name"], {"launch_with": "proton"})
        library.refresh_shortcuts(entry)
        self.assertIn(f"StartupWMClass=steam_app_{entry['name']}\n", hidden.read_text())
        library.update_settings(entry["name"], {"launch_with": "auto"})
        library.refresh_shortcuts(entry)
        self.assertNotIn("StartupWMClass=", hidden.read_text())

    def test_play_creates_hidden_taskbar_entry_before_launch(self):
        library = self.library
        entry = library.create("Train")
        icon = library.capture(entry["name"]) / "icons/abc.png"
        hidden = library.taskbar_path(entry["name"])
        def spawn(*args, **kwargs):
            self.assertIn("NoDisplay=true\n", hidden.read_text())
            self.assertIn(f"Icon={icon}\n", hidden.read_text())
        with patch.object(library, "running", return_value=set()), \
                patch.object(library, "command", return_value=([str(library.launcher)], {})), \
                patch.object(library, "icon", return_value=icon), \
                patch.object(core.subprocess, "Popen", side_effect=spawn) as popen:
            library.start(entry)
        popen.assert_called_once()

    def test_a_deleted_sandbox_gets_no_shortcut_again(self):
        library = self.shortcut_library()
        entry = library.create("Train")
        name = entry["name"]
        hidden = library.taskbar_path(name)
        shutil.rmtree(library.capture(name))
        library.set_shortcut(name, "menu", True)
        self.assertFalse(hidden.exists())
        library.refresh_shortcuts(entry)
        self.assertFalse(hidden.exists())

    def test_start_does_not_recreate_a_deleted_sandbox_or_its_log(self):
        entry = self.library.create("game")
        capture = self.library.capture(entry["name"])
        shutil.rmtree(capture)
        with patch.object(self.library, "running", return_value=set()), \
                patch.object(self.library, "command", return_value=(["bash"], {})), \
                patch.object(self.library, "refresh_shortcuts"), \
                patch("subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "no longer exists"):
                self.library.start(entry)
        popen.assert_not_called()
        self.assertFalse(capture.exists())

    def test_start_takes_the_lock_sandbox_game_uses(self):
        entry = self.library.create("game")
        lock = self.library.root / ".locks" / entry["name"]
        lock.parent.mkdir()
        fd = os.open(lock, os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with patch.object(self.library, "running", return_value=set()), \
                    patch.object(self.library, "command", return_value=(["bash"], {})), \
                    patch.object(self.library, "refresh_shortcuts"), \
                    patch("subprocess.Popen") as popen:
                with self.assertRaisesRegex(ValueError, "running"):
                    self.library.start(entry)
            popen.assert_not_called()
        finally:
            os.close(fd)

    def test_start_leaves_the_sandbox_lock_for_the_launch(self):
        entry = self.library.create("game")
        with patch.object(self.library, "running", return_value=set()), \
                patch.object(self.library, "command", return_value=(["bash"], {})), \
                patch.object(self.library, "refresh_shortcuts"), \
                patch("subprocess.Popen"):
            self.library.start(entry)
        lock = self.library.root / ".locks" / entry["name"]
        fd = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        self.assertEqual(self.library.log_path(entry["name"]).read_bytes(), b"")

    def test_desktop_shortcuts_need_a_desktop_folder_other_than_home(self):
        config = self.home / "xdg-config"
        library = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"), home=self.home,
                               config=config / "sandbox-game", data=self.home / "data")
        entry = library.create("game")
        config.mkdir(exist_ok=True)
        self.assertIsNone(library.desktop_folder())  # ~/Desktop is not there
        (config / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="$HOME/"\n')
        # What user-dirs.dirs sets to turn the desktop folder off.
        self.assertIsNone(library.desktop_folder())
        with self.assertRaisesRegex(ValueError, "desktop folder"):
            library.set_shortcut(entry["name"], "desktop", True)
        self.assertFalse(any(self.home.glob("*.desktop")))
        (self.home / "Schreibtisch").mkdir()
        (config / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="$HOME/Schreibtisch"\n')
        self.assertEqual(library.desktop_folder(), self.home.resolve() / "Schreibtisch")
        with self.assertRaises(ValueError):
            library.set_shortcut("../game", "menu", True)

    def test_user_dirs_follow_the_library_config_and_never_home_prefixes(self):
        config = self.home / "config-root"
        library = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"), home=self.home,
                               config=config / "sandbox-game")
        config.mkdir()
        (config / "user-dirs.dirs").write_text(
            'XDG_DESKTOP_DIR="$HOME/Custom Desktop"\n'
            'XDG_DOCUMENTS_DIR="$HOME_EXTRA/Documents"\n'
            'XDG_MUSIC_DIR="$HOME/Music"\n')
        host = self.home / "host-config"
        host.mkdir()
        (host / "user-dirs.dirs").write_text('XDG_DESKTOP_DIR="$HOME/Host Desktop"\n')
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(host)}):
            folders = library.user_dirs()
        self.assertEqual(folders["DESKTOP"], self.home.resolve() / "Custom Desktop")
        self.assertEqual(folders["MUSIC"], self.home.resolve() / "Music")
        self.assertNotIn("DOCUMENTS", folders)

    def test_an_unlocated_game_is_not_started_from_the_current_folder(self):
        capture = self.library.root / "old-game"
        capture.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "missing"):
            self.library.command(self.library.entry("old-game"))

    def run_launch(self, name):
        record = self.home / "dialog.json"
        env = {**os.environ, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / ".config"),
               "SANDBOX_DIALOG": str(ROOT / "tests/dialog_recorder.py"), "DIALOG_RECORD": str(record)}
        result = subprocess.run([str(repo_path("sandbox-manager")), "--launch", name], env=env,
                                capture_output=True, text=True, timeout=30)
        return result, json.loads(record.read_text()) if record.exists() else None

    def test_a_shortcut_to_a_deleted_or_unready_sandbox_explains_itself(self):
        result, shown = self.run_launch("deleted-game")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(shown[0], "error")
        self.assertIn("no longer exists", shown[-1])
        library = core.Library(repo_path("sandbox-game"), ROOT, repo_path("Sandbox game"), home=self.home,
                               config=self.home / ".config/sandbox-game")
        entry = library.create("Game name")
        result, shown = self.run_launch(entry["name"])
        self.assertEqual(result.returncode, 1)
        self.assertEqual(shown[:2], ["error", "--title=Game name"])
        self.assertIn("Programs page", shown[-1])

    def test_launch_reports_an_unreadable_log_without_a_traceback(self):
        import runpy
        module = runpy.run_path(str(repo_path("sandbox-manager")))
        class Library:
            def capture(self, name):
                return self
            def is_dir(self):
                return True
            def entry(self, name):
                return {"name": name, "title": "Game", "kind": "windows", "program": "/game/play.exe"}
            def start(self, entry):
                return self
            def wait(self):
                return 1
            def read_log(self, name):
                raise OSError("unreadable")
            def log_path(self, name):
                return self.home / "log"
        library = Library()
        library.home = self.home
        globals_ = module["launch"].__globals__
        globals_["make_library"] = lambda: library
        shown = []
        globals_["show"] = lambda *args: shown.append(args)
        self.assertEqual(module["launch"]("game"), 1)
        self.assertEqual(shown[0][0], "log")
        self.assertIn("Cannot read the launch log: unreadable", shown[0][2])

    def test_environment_editor_writes_only_the_chosen_files_own_list(self):
        entry = self.library.create("game")
        name = entry["name"]
        self.library.update_settings(name, {"env": "DXVK_HUD=1"}, defaults=True)
        self.library.save_preferences(name, {"scope": "game", "env": ""})
        self.assertNotIn("env", self.library.scope_settings(name))
        self.assertEqual(self.library.settings(name)["env"], "DXVK_HUD=1")
        self.library.save_preferences(name, {"scope": "game", "env": "GAME=1"})
        self.library.save_preferences(name, {"scope": "all", "env": "ALL=1"})
        self.assertEqual(self.library.scope_settings(name)["env"], "GAME=1")
        self.assertEqual(self.library.scope_settings(name, True)["env"], "ALL=1")
        # A file that says "no variables" keeps saying it.
        self.library.update_settings(name, {"env": ""})
        self.library.save_preferences(name, {"scope": "game", "env": ""})
        self.assertEqual(self.library.settings(name)["env"], "")
        for bad in ("NAME", "1A=b", "A=b\nB=c"):
            with self.subTest(env=bad), self.assertRaises(ValueError):
                self.library.save_preferences(name, {"scope": "game", "env": bad})

    def test_saved_preferences_match_the_file_manager_window(self):
        entry = self.library.create("game")
        name = entry["name"]
        self.library.update_settings(name, {"gamescope_args": "-W 1280 -H 720"}, defaults=True)
        self.library.save_preferences(name, {"scope": "game", "gamescope_resolution": "1280x720",
                                             "gamescope_fullscreen": "0"})
        # Equal to the defaults: the game keeps following them.
        self.assertNotIn("gamescope_args", self.library.scope_settings(name))
        for result in ({"lan_allow": "not-an-address"}, {"hosts": "10.0.0.1"}, {"unknown_key": "1"}):
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.library.save_preferences(name, {"scope": "game", **result})

    def test_required_protections_are_saved_inherited_and_validated(self):
        entry = self.library.create("game")
        name = entry["name"]
        names = "offline,pasta-domain,allowlist,separate-uid,virtual-gpu,microvm"
        self.library.save_preferences(name, {"scope": "game", "require": names})
        self.assertEqual(self.library.scope_settings(name)["require"], names)
        self.library.save_preferences(name, {"scope": "game", "require": "landlock,limits"})
        self.assertEqual(self.library.scope_settings(name)["require"], "landlock,limits")
        # Nothing required and nothing to turn off: no key.
        self.library.save_preferences(name, {"scope": "game", "require": ""})
        self.assertNotIn("require", self.library.scope_settings(name))
        self.library.save_preferences(name, {"scope": "all", "require": "seccomp"})
        self.assertEqual(self.library.settings(name)["require"], "seccomp")
        # The game follows the defaults until it says otherwise, even "none".
        self.library.save_preferences(name, {"scope": "game", "require": ""})
        self.assertEqual(self.library.scope_settings(name)["require"], "")
        self.assertEqual(self.library.settings(name)["require"], "")
        for bad in ("all", "landlock,nothing", "landlock limits"):
            with self.subTest(require=bad), self.assertRaises(ValueError):
                self.library.save_preferences(name, {"scope": "game", "require": bad})

    def test_defaults_can_be_read_and_saved_without_a_sandbox(self):
        self.assertEqual(self.library.scope_settings(None, defaults=True), {})
        self.library.save_preferences(None, {"scope": "all", "net": "1", "separate_uid": "systemd",
                                             "seccomp_policy": "allowlist", "env": "DEFAULT=1"})
        defaults = self.library.scope_settings(None, defaults=True)
        self.assertEqual(defaults["separate_uid"], "systemd")
        self.assertEqual(defaults["seccomp_policy"], "allowlist")
        self.assertEqual(defaults["env"], "DEFAULT=1")
        self.assertFalse(self.library.root.exists())
        self.assertFalse((self.library.config / "games").exists())
        for scope in ("game", "clear"):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                self.library.save_preferences(None, {"scope": scope})
            self.assertEqual(self.library.scope_settings(None, defaults=True), defaults)
        name = self.library.create("game")["name"]
        self.library.save_preferences(name, {"scope": "game", "net": "0", "separate_uid": "0"})
        own = self.library.scope_settings(name)
        self.library.save_preferences(None, {"scope": "all", "net": "1", "separate_uid": "1"})
        self.assertEqual(self.library.scope_settings(name), own)
        self.assertEqual(self.library.settings(name)["separate_uid"], "0")

    def test_security_choices_save_each_scope_and_restore_inheritance(self):
        name = self.library.create("game")["name"]
        defaults = {"separate_uid": "systemd", "seccomp_policy": "allowlist", "seccomp": "enforce"}
        self.library.save_preferences(name, {"scope": "all", **defaults})
        self.assertEqual({k: self.library.settings(name)[k] for k in defaults}, defaults)
        own = {"separate_uid": "0", "seccomp_policy": "denylist", "seccomp": "log"}
        self.library.save_preferences(name, {"scope": "game", **own})
        self.assertEqual({k: self.library.settings(name)[k] for k in own}, own)
        self.library.save_preferences(name, {"scope": "game", **dict.fromkeys(own, "")})
        self.assertTrue(own.keys().isdisjoint(self.library.scope_settings(name)))
        self.assertEqual({k: self.library.settings(name)[k] for k in defaults}, defaults)
        self.library.save_preferences(name, {"scope": "all", **dict.fromkeys(own, "")})
        self.assertTrue(own.keys().isdisjoint(self.library.settings(name)))
        self.library.save_preferences(name, {"scope": "game", "separate_uid": "1"})
        self.library.save_preferences(name, {"scope": "game", "net": "1"})
        self.assertEqual(self.library.settings(name)["separate_uid"], "1")
        before = self.library.scope_settings(name)
        for key, bad in (("separate_uid", "auto"), ("seccomp_policy", "off"), ("seccomp", "off")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.library.save_preferences(name, {"scope": "game", key: bad})
            self.assertEqual(self.library.scope_settings(name), before)

    def test_uid_backend_is_read_from_the_capture_as_sandbox_game_does(self):
        name = self.library.create("game")["name"]
        capture = self.library.capture(name)
        self.assertEqual(self.library.uid_backend(name), "")
        (capture / "managed-uid").write_text("1\n")
        self.assertEqual(self.library.uid_backend(name), "systemd")
        (capture / "uid").write_text("150001\n")
        self.assertEqual(self.library.uid_backend(name), "1")

    def test_legacy_dialog_response_preserves_security_instead_of_copying_or_clearing_it(self):
        import runpy
        Preferences = runpy.run_path(str(repo_path("sandbox-game-dialog")))["Preferences"]
        name = self.library.create("game")["name"]
        defaults = {"separate_uid": "systemd", "seccomp_policy": "allowlist", "seccomp": "log"}
        self.library.save_preferences(name, {"scope": "all", **defaults})
        state = Preferences({"engine": "native", "values": self.library.settings(name)})
        self.library.save_preferences(name, state.result())
        self.assertTrue(defaults.keys().isdisjoint(self.library.scope_settings(name)))
        state.set_scope("all")
        self.library.save_preferences(name, state.result())
        self.assertEqual({k: self.library.scope_settings(name, True)[k] for k in defaults}, defaults)

    def test_security_preferences_override_and_export_environment(self):
        name = self.library.create("game")["name"]
        variables = {"SANDBOX_SEPARATE_UID": "systemd", "SANDBOX_SECCOMP_POLICY": "allowlist",
                     "SANDBOX_SECCOMP": "log"}
        script = '''security_prefs || exit
python3 -c 'import os,json; print(json.dumps([os.environ.get(k) for k in
["SANDBOX_SEPARATE_UID", "SANDBOX_SECCOMP_POLICY", "SANDBOX_SECCOMP"]]))'
'''
        def effective():
            result = self.library.shared(name, script)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)
        with patch.dict(os.environ, variables):
            self.assertEqual(effective(), ["systemd", "allowlist", "log"])
            self.library.save_preferences(name, {"scope": "all", "separate_uid": "1",
                                                  "seccomp_policy": "denylist", "seccomp": "enforce"})
            self.assertEqual(effective(), ["1", "denylist", "enforce"])
            self.library.save_preferences(name, {"scope": "game", "separate_uid": "0",
                                                  "seccomp_policy": "allowlist", "seccomp": "log"})
            self.assertEqual(effective(), ["0", "allowlist", "log"])
            self.library.save_preferences(name, {"scope": "game", "separate_uid": "systemd"})
            self.assertEqual(effective(), ["systemd", "allowlist", "log"])

    def test_installers_in_shared_folders_see_only_their_own_files(self):
        entry = self.library.create("game")
        for folder in (self.home, self.home / "Downloads"):
            with self.subTest(folder=folder):
                folder.mkdir(exist_ok=True)
                installer = folder / "setup_game.exe"
                installer.write_text("installer")
                (folder / "setup_game-1.bin").write_text("data")
                (folder / "private.txt").write_text("secret")
                command, _ = self.library.command(entry, installer=installer)
                self.assertNotIn(str(folder), command)
                binds = [command[i + 1:i + 3] for i, word in enumerate(command[:command.index("--")])
                         if word == "--ro"]
                self.assertEqual(sorted(binds), [[str(installer), "/installer/setup_game.exe"],
                                         [str(folder / "setup_game-1.bin"), "/installer/setup_game-1.bin"]][::-1])
        msi = self.home / "Downloads/package.msi"
        msi.write_text("msi")
        (msi.parent / "Data1.cab").write_text("cabinet")
        command, _ = self.library.command(entry, installer=msi)
        self.assertIn("/installer/Data1.cab", command)
        dedicated = self.home / "Downloads/Game Setup"
        (dedicated / "data").mkdir(parents=True)
        (dedicated / "setup.exe").write_text("installer")
        command, _ = self.library.command(entry, installer=dedicated / "setup.exe")
        self.assertEqual(command[command.index("--ro") + 1:command.index("--ro") + 3], [str(dedicated), "/installer"])

    def test_installers_in_world_writable_folders_mount_only_the_chosen_file(self):
        entry = self.library.create("game")
        folder = self.home / "shared"
        folder.mkdir()
        folder.chmod(0o777)
        installer = folder / "setup_game.exe"
        installer.write_text("installer")
        (folder / "setup_game-1.bin").write_text("data")
        (folder / "Data1.cab").write_text("cabinet")
        command, _ = self.library.command(entry, installer=installer)
        self.assertNotIn(str(folder), command)
        binds = [command[i + 1:i + 3] for i, word in enumerate(command[:command.index("--")])
                 if word == "--ro"]
        self.assertEqual(binds, [[str(installer), "/installer/setup_game.exe"]])

    def test_windows_drive_must_be_a_real_folder_in_the_sandbox(self):
        entry = self.library.create("game")
        prefix = self.library.capture(entry["name"]) / "compat/pfx"
        prefix.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "no Windows drive"):
            self.library.windows_drive(entry["name"])
        (prefix / "evil.html").write_text("<script></script>")
        (prefix / "drive_c").symlink_to("evil.html")
        with self.assertRaisesRegex(ValueError, "not a folder"):
            self.library.windows_drive(entry["name"])
        (prefix / "drive_c").unlink()
        (prefix / "drive_c").write_text("a file")
        with self.assertRaises(ValueError):
            self.library.windows_drive(entry["name"])
        self.assertEqual(self.library.programs(entry), [])
        (prefix / "drive_c").unlink()
        (prefix / "drive_c").mkdir()
        self.assertEqual(self.library.windows_drive(entry["name"]), prefix / "drive_c")

    def test_new_sandbox_does_not_reuse_a_deleted_ones_settings_or_log(self):
        first = self.library.create("Foo")
        self.library.update_settings(first["name"], {"private_hosts": "1", "env": "OLD=1"})
        shutil.rmtree(self.library.capture(first["name"]))   # --delete keeps the preferences
        second = self.library.create("Foo")
        self.assertNotEqual(second["name"], first["name"])
        self.assertNotIn("env", self.library.settings(second["name"]))
        self.library.old_log_path("bar").write_text("old log")
        self.assertNotEqual(self.library.create("Bar")["name"], "bar")

    def test_log_reading_tolerates_windows_encodings_and_bounds_large_logs(self):
        entry = self.library.create("game")
        self.library.log_path(entry["name"]).write_bytes(b"x" * 300000 + b"\xff error")
        log = self.library.read_log(entry["name"])
        self.assertLessEqual(len(log), 256 * 1024)
        self.assertTrue(log.endswith("\ufffd error"))

    def test_the_lock_folder_is_no_sandbox(self):
        entry = self.library.create("game")
        self.assertTrue((self.library.root / ".trackerignore").is_file())
        (self.library.root / ".locks").mkdir()
        (self.library.root / ".locks" / entry["name"]).write_text("")
        self.assertEqual([e["name"] for e in self.library.entries()], [entry["name"]])
        for name in (".locks", ".trackerignore"):
            with self.assertRaises(ValueError):
                self.library.capture(name)

    def test_valid_name_accepts_exactly_what_the_bash_one_does(self):
        names = ["game", "Game-2", "a.b_c", "0start", "..hidden", "x", "a--b",
                 "game-", "locks", "-game", "-", "", "game name", "game/other",
                 "game\tother", "@game", "game@", ".", "..", ".locks",
                 ".trackerignore", "trackerignore"]
        script = '. "$1" && valid_name "$2"'
        for name in names:
            with self.subTest(name=name):
                bash = subprocess.run(["bash", "-c", script, "valid_name",
                                       str(repo_path("sandbox-game-lib")), name],
                                      capture_output=True).returncode == 0
                self.assertEqual(core.valid_name(name), bash)

    def test_logs_live_in_the_sandbox_folder_and_older_ones_still_show(self):
        entry = self.library.create("game")
        self.assertEqual(self.library.log_path(entry["name"]),
                         self.library.capture(entry["name"]) / "lastrun.log")
        self.assertEqual(self.library.read_log(entry["name"]), "No launch log yet.")
        # Left beside the folder by a launch before the move.
        self.library.old_log_path(entry["name"]).write_text("older launch")
        self.assertEqual(self.library.read_log(entry["name"]), "older launch")
        self.library.log_path(entry["name"]).write_text("this launch")
        self.assertEqual(self.library.read_log(entry["name"]), "this launch")


if __name__ == "__main__":
    unittest.main()
