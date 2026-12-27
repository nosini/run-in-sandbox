#!/usr/bin/env python3
"""Regression tests for the Nautilus scripts, install.sh, get-satellite.sh,
nwjs-casefold.js and the shell completions.

Run on the host: python3 -m unittest tests.test_scripts_and_completions -v
"""
import hashlib
import json
import os
import re
import resource
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
SAFE_PATH = "/usr/bin:/bin"


def read(name):
    return repo_path(name).read_text(encoding="utf-8")


def godot_pack(version=(4, 2, 2), fmt=2, files=(), flags=0, at=0):
    """A synthetic Godot pack; FILES are (path, file flags[, contents])
    tuples. Written as Godot's exporter does: 4.x leaves out res://, every
    path is padded with NULs to a multiple of four bytes, and the contents
    follow the directory. AT is where the pack starts in the file holding it
    (an .exe it is embedded in): 3.x counts file offsets from that file's
    start, 4.0-4.3 from an absolute file base, 4.4 (flag 2) and later from
    the pack's start."""
    major, minor, patch = version
    files = [(path, *rest) for path, *rest in files]
    raws = []
    for path, *_ in files:
        if fmt != 1:
            path = path.removeprefix("res://")
        raw = path.encode("utf-8")
        raws.append(raw + b"\0" * (-len(raw) % 4))
    tail = 32 + (4 if fmt != 1 else 0)
    directory_size = 4 + sum(4 + len(raw) + tail for raw in raws)
    salt = b"\0" * 32 if fmt == 4 and flags & 1 and flags & 4 else b""
    head = {1: 20 + 64, 2: 20 + 12 + 64}.get(fmt, 20 + 20 + len(salt))
    data_start = head + directory_size          # from the pack's start
    if fmt == 1:
        file_base, offset_base = 0, at + data_start
    elif fmt == 2 and not flags & 2:
        file_base, offset_base = at + data_start, 0
    else:
        file_base, offset_base = data_start, 0

    entries, data = [], b""
    for raw, (path, *rest) in zip(raws, files):
        file_flags = rest[0] if rest else 0
        contents = rest[1] if len(rest) > 1 else b""
        entry = (struct.pack("<I", len(raw)) + raw
                 + struct.pack("<QQ16s", offset_base + len(data), len(contents), b"\0" * 16))
        if fmt != 1:
            entry += struct.pack("<I", file_flags)
        entries.append(entry)
        data += contents
    directory = struct.pack("<I", len(files)) + b"".join(entries)

    header = struct.pack("<4sIIII", b"GDPC", fmt, major, minor, patch)
    if fmt == 1:
        return header + b"\0" * (16 * 4) + directory + data
    if fmt == 2:
        return header + struct.pack("<IQ", flags, file_base) + b"\0" * (16 * 4) + directory + data
    # Formats 3 and 4 put the directory at an offset from the pack's start.
    return header + struct.pack("<IQQ", flags, file_base, head) + salt + directory + data


def project_binary(settings):
    """A Godot project.binary holding SETTINGS, (key, value) pairs in file
    order: bools and strings, encoded as Godot 3 and 4 both do."""
    data = b"ECFG" + struct.pack("<I", len(settings))
    for key, value in settings:
        if isinstance(value, bool):
            raw = struct.pack("<II", 1, value)
        else:
            text = value.encode("utf-8")
            raw = struct.pack("<II", 4, len(text)) + text + b"\0" * (-len(text) % 4)
        data += struct.pack("<I", len(key)) + key.encode() + struct.pack("<I", len(raw)) + raw
    return data


def shell_function(name, path):
    """The top-level bash function $name as written in $path."""
    match = re.search(rf"^{re.escape(name)}\(\) \{{.*?^\}}\n",
                      read(path), re.M | re.S)
    if not match:
        raise AssertionError(f"function {name} not found in {path}")
    return match.group(0)


class ScriptTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sandbox-scripts-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)

    def write_exec(self, path, body):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def game_home(self):
        """A throwaway HOME with a game folder and the shared library."""
        home = self.base / "home"
        game = home / "game"
        game.mkdir(parents=True)
        helpers = home / ".local" / "lib" / "sandbox-game"
        helpers.mkdir(parents=True)
        (helpers / "sandbox-game-lib").symlink_to(repo_path("sandbox-game-lib"))
        return home, game.resolve()

    def backend(self):
        """A sandbox-game stand-in that records how it was called."""
        record = self.base / "record"
        backend = self.write_exec(self.base / "backend", f"""#!/bin/bash
printf '%s\\n' "$*" >> {shlex.quote(str(record))}
[ "$1" != --print-name ] || printf '%s\\n' "${{FAKE_NAME:-derived}}"
exit 0
""")
        return backend, record

    def dialog(self, rc):
        return self.write_exec(self.base / "dialog", f"""#!/bin/bash
case "${{1:-}}" in
    pick|preferences) cat >/dev/null 2>&1 || true ;;
esac
exit {rc}
""")

    def script_env(self, home, **extra):
        env = {**os.environ,
               "HOME": str(home),
               "PATH": SAFE_PATH,
               "XDG_CONFIG_HOME": str(home / ".config"),
               "XDG_DATA_HOME": str(home / ".local" / "share")}
        env.pop("SANDBOX_BACKEND", None)
        env.pop("SANDBOX_GAME_NAME", None)
        env.pop("SANDBOX_DIALOG", None)
        env.update({key: str(value) for key, value in extra.items()})
        return env


class NautilusScriptTests(ScriptTestCase):
    def test_pick_cancels_quietly_but_reports_a_dialog_failure(self):
        harness = self.base / "pick.sh"
        harness.write_text(
            "die() { printf 'DIE:%s\\n' \"$1\" >&2; exit 1; }\n"
            "dialog() { cat >/dev/null; exit \"${DIALOG_RC:-0}\"; }\n"
            + shell_function("pick", "Sandbox game")
            + '\nif pick "$@"; then printf "PICKED=<%s>\\n" "$PICKED";'
              ' else printf "CANCELLED\\n"; fi\n',
            encoding="utf-8")

        def run(*args, rc=0):
            env = {**os.environ, "DIALOG_RC": str(rc), "PATH": SAFE_PATH}
            return subprocess.run(["bash", str(harness), *args], env=env,
                                  capture_output=True, text=True)

        chosen = run("/games", "/games/one")
        self.assertEqual(chosen.returncode, 0)
        self.assertEqual(chosen.stdout, "PICKED=</games/one>\n")

        cancelled = run("/games", "/games/a", "/games/b", rc=1)
        self.assertEqual(cancelled.returncode, 0)
        self.assertEqual(cancelled.stdout, "CANCELLED\n")
        self.assertEqual(cancelled.stderr, "")

        broken = run("/games", "/games/a", "/games/b", rc=2)
        self.assertNotEqual(broken.returncode, 0)
        self.assertEqual(broken.stdout, "")
        self.assertIn("Cannot show the launcher picker", broken.stderr)

        # The callers must carry the picker's status, not turn a failure into
        # "nothing chosen" and exit 0.
        game = read("Sandbox game")
        self.assertNotIn('LAUNCHER="$(pick', game)
        self.assertEqual(game.count('pick "$GAMEDIR"'), 3)
        self.assertEqual(game.count("LAUNCHER=\"$PICKED\""), 3)

    def test_preferences_and_stop_honour_backend_and_game_name(self):
        home, game = self.game_home()
        backend, record = self.backend()

        prefs = subprocess.run(
            [str(repo_path("Sandbox game preferences"))],
            env=self.script_env(home, SANDBOX_BACKEND=backend,
                                SANDBOX_GAME_NAME="custom",
                                SANDBOX_DIALOG=self.dialog(1),
                                NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=str(game) + "\n"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(prefs.returncode, 0, prefs.stderr)
        lines = record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], f"--print-name --name custom {game}")
        record.unlink()

        stop = subprocess.run(
            [str(repo_path("Stop sandboxed game"))],
            env=self.script_env(home, SANDBOX_BACKEND=backend,
                                SANDBOX_GAME_NAME="custom",
                                SANDBOX_DIALOG=self.dialog(0),
                                NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=str(game) + "\n"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        lines = record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], f"--print-name --name custom {game}")
        self.assertEqual(lines[1], "--stop derived")
        record.unlink()

        # Without the override the name still comes from the folder.
        stop = subprocess.run(
            [str(repo_path("Stop sandboxed game"))],
            env=self.script_env(home, SANDBOX_BACKEND=backend,
                                SANDBOX_DIALOG=self.dialog(0),
                                NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=str(game) + "\n"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        lines = record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], f"--print-name {game}")
        self.assertEqual(lines[1], "--stop derived")

    def test_preferences_forwards_virtual_gpu_in_dialog_request(self):
        home, game = self.game_home()
        backend, _ = self.backend()
        req_file = Path(home) / "dialog-request.json"
        dialog = Path(home) / "capture-dialog"
        dialog.write_text(
            "#!/usr/bin/python3\n"
            f"import sys; open({str(req_file)!r}, 'w').write(sys.stdin.read())\n"
            "sys.exit(1)\n")
        dialog.chmod(0o755)
        prefs_dir = Path(home) / ".config/sandbox-game/games"
        prefs_dir.mkdir(parents=True)
        (prefs_dir / "derived").write_text("virtual_gpu=1\n")
        res = subprocess.run(
            [str(repo_path("Sandbox game preferences"))],
            env=self.script_env(home, SANDBOX_BACKEND=backend,
                                SANDBOX_DIALOG=str(dialog),
                                NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=str(game) + "\n"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(req_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["values"].get("virtual_gpu"), "1")

    def test_die_prints_filenames_without_escape_processing(self):
        name = r"a\nb\tc\\d%s"
        for script in ("Sandbox game", "Sandbox game preferences",
                       "Stop sandboxed game"):
            with self.subTest(script=script):
                harness = ("notify-send() { :; }\n"
                           + shell_function("die", script)
                           + '\ndie "$1"\n')
                result = subprocess.run(
                    ["bash", "-c", harness, "die-test", name],
                    env={**os.environ, "PATH": SAFE_PATH},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, name + "\n")
                self.assertEqual(result.stdout, "")


class InstallCleanupTests(ScriptTestCase):
    def test_one_exit_trap_cleans_the_download_and_selinux_trees(self):
        source = read("install.sh")
        self.assertEqual(len(re.findall(r"(?m)^trap\b", source)), 1)
        self.assertIn("trap cleanup_tmp EXIT", source)
        self.assertNotIn('trap \'rm -rf', source)
        self.assertRegex(source,
                         r'TMP="\$\(mktemp -d\)"; CLEANUP_DIRS\+=\("\$TMP"\)')
        self.assertRegex(source,
                         r'BUILD="\$\(mktemp -d\)"; CLEANUP_DIRS\+=\("\$BUILD"\)')

        start = source.index("CLEANUP_DIRS=()")
        end = source.index("trap cleanup_tmp EXIT") + len("trap cleanup_tmp EXIT")
        dirs = self.base / "dirs"
        harness = "set -euo pipefail\n" + source[start:end] + textwrap.dedent(f"""

            TMP="$(mktemp -d {shlex.quote(str(self.base / 'tmp.XXXXXX'))})"
            CLEANUP_DIRS+=("$TMP")
            BUILD="$(mktemp -d {shlex.quote(str(self.base / 'build.XXXXXX'))})"
            CLEANUP_DIRS+=("$BUILD")
            printf '%s\\n%s\\n' "$TMP" "$BUILD" > {shlex.quote(str(dirs))}
            """)
        result = subprocess.run(["bash", "-c", harness], capture_output=True,
                                text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        made = [Path(line) for line in dirs.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(made), 2)
        for path in made:
            self.assertFalse(path.exists(), f"{path} was left behind")


class SatelliteTests(ScriptTestCase):
    def satellite_copy(self, text=None):
        root = self.base / "root"
        (root / "scripts").mkdir(parents=True)
        script = root / "scripts/get-satellite.sh"
        script.write_text(text if text is not None else read("get-satellite.sh"),
                          encoding="utf-8")
        return root, script

    def satellite_stubs(self, commit='e22d5d28c4f22b2f5edd5f2071a4a5ef85df7d57'):
        stubbin = self.base / "bin"
        stubbin.mkdir()
        self.write_exec(stubbin / "pkg-config", "#!/bin/bash\nexit 0\n")
        self.write_exec(stubbin / "clang", "#!/bin/bash\nexit 0\n")
        self.write_exec(stubbin / "cargo", """#!/bin/bash
mkdir -p "$CARGO_TARGET_DIR/release"
printf 'binary\\n' > "$CARGO_TARGET_DIR/release/xwayland-satellite"
""")
        mark = self.base / "checked-out"
        log = self.base / "git.log"
        self.write_exec(stubbin / "git", f"""#!/bin/bash
printf '%s\\n' "$*" >> {shlex.quote(str(log))}
case "$*" in
    *" rev-parse FETCH_HEAD")
        printf '%s\\n' "${{FAKE_REV:-{commit}}}" ;;
    *" checkout "*)
        [ -z {shlex.quote(str(mark))} ] || : > {shlex.quote(str(mark))}
        work=""
        previous=""
        for argument in "$@"; do
            [ "$previous" != -C ] || work=$argument
            previous=$argument
        done
        [ -z "$work" ] || printf 'licence\\n' > "$work/LICENSE" ;;
esac
exit 0
""")
        return stubbin, mark, log

    def test_fetched_commit_is_checked_before_checkout(self):
        stubbin, mark, log = self.satellite_stubs()
        _, script = self.satellite_copy()
        home = self.base / "home"
        home.mkdir()
        env = {**os.environ, "HOME": str(home), "PATH": str(stubbin) + ":" + SAFE_PATH,
               "FAKE_REV": "0" * 40,
               "SATELLITE_BUILD_DIR": str(self.base / "build")}
        result = subprocess.run(["bash", str(script), "--from-source"], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Fetched source is not commit", result.stderr)
        self.assertFalse(mark.exists(), "git checkout ran before the commit check")
        self.assertNotIn("checkout", log.read_text(encoding="utf-8"))

    def test_source_build_checks_out_with_hooks_disabled(self):
        stubbin, mark, log = self.satellite_stubs()
        root, script = self.satellite_copy()
        home = self.base / "home"
        home.mkdir()
        env = {**os.environ, "HOME": str(home), "PATH": str(stubbin) + ":" + SAFE_PATH,
               "SATELLITE_BUILD_DIR": str(self.base / "build")}
        result = subprocess.run(["bash", str(script), "--from-source"], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(mark.exists())
        checkout = [line for line in log.read_text(encoding="utf-8").splitlines()
                    if " checkout " in line]
        self.assertEqual(len(checkout), 1)
        self.assertIn("core.hooksPath=/dev/null", checkout[0])
        helpers = home / ".local/lib/sandbox-game"
        self.assertTrue((helpers / "sandbox-xwayland-satellite").exists())
        self.assertTrue((helpers / "satellite-LICENSE").exists())
        self.assertFalse((root / "sandbox-xwayland-satellite").exists())
        self.assertFalse((root / "satellite-LICENSE").exists())

    def test_downloaded_hash_is_taken_from_the_file_itself(self):
        asset = b"satellite payload\n"
        text = read("get-satellite.sh")
        digest = hashlib.sha256(asset).hexdigest()
        text = re.sub(r"(?m)^SHA256=.*$", f"SHA256={digest}", text)
        self.assertNotIn("sha256sum --check", text)
        root, script = self.satellite_copy(text)

        stubbin = self.base / "bin"
        stubbin.mkdir()
        asset_file = self.base / "asset"
        asset_file.write_bytes(asset)
        self.write_exec(stubbin / "curl", f"""#!/bin/bash
out=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -o) out=$2; shift 2 ;;
        *) shift ;;
    esac
done
cat {shlex.quote(str(asset_file))} > "$out"
""")
        commit = re.search(r"(?m)^COMMIT=(\S+)$", text).group(1)
        self.write_exec(stubbin / "tar", f"""#!/bin/bash
destination=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -C) destination=$2; shift 2 ;;
        *) shift ;;
    esac
done
mkdir -p "$destination/xwayland-satellite"
printf '%s\\n' {shlex.quote(commit)} > "$destination/xwayland-satellite/COMMIT"
printf 'licence\\n' > "$destination/xwayland-satellite/LICENSE"
printf 'binary\\n' > "$destination/xwayland-satellite/xwayland-satellite"
""")

        # A backslash and a newline in the work directory used to split the
        # "hash  filename" line that sha256sum --check read.
        build = self.base / "build\\slash\nnewline"
        home = self.base / "home"
        home.mkdir()
        env = {**os.environ, "HOME": str(home), "PATH": str(stubbin) + ":" + SAFE_PATH,
               "SATELLITE_BUILD_DIR": str(build)}
        result = subprocess.run(["bash", str(script)], env=env,
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed", result.stdout)
        helpers = home / ".local/lib/sandbox-game"
        self.assertTrue((helpers / "sandbox-xwayland-satellite").exists())
        self.assertTrue((helpers / "satellite-LICENSE").exists())
        self.assertFalse((root / "sandbox-xwayland-satellite").exists())
        self.assertFalse((root / "satellite-LICENSE").exists())


class CasefoldTests(ScriptTestCase):
    HARNESS = r"""
const real = require("fs");
const path = require("path");
const url = require("url");
const util = require("util");
const vm = require("vm");
const os = require("os");

const source = real.readFileSync(process.argv[2], "utf8");
const root = real.mkdtempSync(path.join(os.tmpdir(), "casefold-test-"));
process.on("exit", () => real.rmSync(root, { recursive: true, force: true }));
real.mkdirSync(path.join(root, "img/pictures"), { recursive: true });
real.writeFileSync(path.join(root, "img/pictures/b.png"), "PNGDATA");
real.mkdirSync(path.join(root, "save"));
real.writeFileSync(path.join(root, "save/Old.sav"), "OLD");

const seen = [];
const fake = {};
for (const name of ["existsSync", "readdirSync", "readFileSync", "writeFileSync",
                    "mkdirSync", "openSync", "statSync", "lstatSync", "accessSync",
                    "realpathSync", "readlinkSync", "opendirSync",
                    "createReadStream", "watch", "watchFile", "unwatchFile",
                    "exists", "access", "stat", "lstat", "readFile", "readdir",
                    "realpath", "readlink", "opendir", "open", "writeFile",
                    "appendFileSync", "appendFile", "mkdir", "createWriteStream",
                    "unlinkSync", "unlink", "rmSync", "rm", "rmdirSync", "rmdir",
                    "truncateSync", "truncate", "chmodSync", "chmod",
                    "utimesSync", "utimes", "copyFileSync", "copyFile", "cpSync",
                    "cp", "linkSync", "link", "renameSync", "rename",
                    "symlinkSync", "symlink"]) {
    if (typeof real[name] === "function") fake[name] = real[name].bind(real);
}
fake.constants = real.constants;
fake.promises = {};
fake.readFileSync = function (...args) {
    seen.push(args[0]);
    return real.readFileSync(...args);
};
fake.exists = function (p, callback) { real.exists(p, callback); };
Object.defineProperty(fake.exists, util.promisify.custom, {
    value: (p) => new Promise((resolve) => fake.exists(p, resolve)),
});
let throwWrite = false;
fake.writeFileSync = function (...args) {
    if (throwWrite) {
        real.writeFileSync(...args);
        throw new Error("partial write");
    }
    return real.writeFileSync(...args);
};

const context = {
    require: (id) => id === "fs" ? fake : id === "path" ? path
                 : id === "url" ? url : id === "util" ? util : require(id),
    nw: { __dirname: root },
    location: { protocol: "chrome-extension:", host: "abc" },
    document: { baseURI: "chrome-extension://abc/" },
    process, Buffer, URL, Promise, Symbol, Map, Set, JSON, console,
    globalThis: null,
};
context.globalThis = context;
vm.createContext(context);
vm.runInContext(source, context);

(async () => {
    const result = {};
    const wrong = path.join(root, "img/pictures/B.png");
    result.bufferContent = fake.readFileSync(Buffer.from(wrong)).toString();
    result.bufferStaysBuffer = Buffer.isBuffer(seen[seen.length - 1]);
    result.bufferResolved = path.relative(root, seen[seen.length - 1].toString());

    const fileUrl = url.pathToFileURL(path.join(root, "img/pictures/B.PNG"));
    result.urlContent = fake.readFileSync(fileUrl).toString();
    result.urlStaysUrl = seen[seen.length - 1] instanceof URL;
    result.urlResolved = path.relative(root, url.fileURLToPath(seen[seen.length - 1]));

    const other = new URL("https://example.com/x");
    try { fake.readFileSync(other); } catch (error) {
        result.nonFileError = error.code;
    }
    result.nonFileUntouched = seen[seen.length - 1] === other;

    result.promisified = await Promise.all([
        util.promisify(fake.exists)(path.join(root, "img/pictures/b.png")),
        util.promisify(fake.exists)(new URL("file://" + path.join(root, "none"))),
    ]);

    try { fake.readFileSync(path.join(root, "save/OLD.sav")); } catch (_) {}
    throwWrite = true;
    try { fake.writeFileSync(path.join(root, "save/NEW.sav"), "NEW"); }
    catch (_) { result.writeThrew = true; }
    throwWrite = false;
    try {
        result.recovered = fake.readFileSync(path.join(root, "save/New.SAV")).toString();
    } catch (error) {
        result.recovered = "ERR:" + error.code;
    }
    console.log(JSON.stringify(result));
})().catch((error) => { console.error(error); process.exit(1); });
"""

    def test_buffer_file_url_promisify_and_throwing_write(self):
        if not shutil.which("node"):
            self.skipTest("node is unavailable")
        harness = self.base / "harness.js"
        harness.write_text(self.HARNESS, encoding="utf-8")
        result = subprocess.run(["node", str(harness), str(repo_path("nwjs-casefold.js"))],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        self.assertEqual(got["bufferContent"], "PNGDATA")
        self.assertTrue(got["bufferStaysBuffer"])
        self.assertEqual(got["bufferResolved"], "img/pictures/b.png")
        self.assertEqual(got["urlContent"], "PNGDATA")
        self.assertTrue(got["urlStaysUrl"])
        self.assertEqual(got["urlResolved"], "img/pictures/b.png")
        self.assertEqual(got["nonFileError"], "ERR_INVALID_URL_SCHEME")
        self.assertTrue(got["nonFileUntouched"])
        self.assertEqual(got["promisified"], [True, False])
        self.assertTrue(got["writeThrew"])
        self.assertEqual(got["recovered"], "NEW")

    def test_unused_inside_helper_is_gone(self):
        self.assertNotIn("function inside(", read("nwjs-casefold.js"))

    def test_duplicate_fold_definition_is_gone(self):
        # Two fold() declarations sat in one scope; the second wins through
        # hoisting, and the first was dead.
        self.assertEqual(read("nwjs-casefold.js").count("function fold("), 1)


class CasefoldBackslashAndAsyncTests(ScriptTestCase):
    """nwjs-casefold.js with Windows-style paths that need no case folding,
    and with calls that fail after changing a folder."""

    HARNESS = r"""
    const real = require("fs");
    const path = require("path");
    const url = require("url");
    const util = require("util");
    const vm = require("vm");
    const os = require("os");

    const source = real.readFileSync(process.argv[2], "utf8");
    const root = real.mkdtempSync(path.join(os.tmpdir(), "casefold-test-"));
    process.on("exit", () => real.rmSync(root, { recursive: true, force: true }));
    real.mkdirSync(path.join(root, "img/pictures"), { recursive: true });
    real.writeFileSync(path.join(root, "img/pictures/b.png"), "PNGDATA");
    real.mkdirSync(path.join(root, "save"));
    real.writeFileSync(path.join(root, "save/Old.sav"), "OLD");

    // A hand of fs whose async writes can be made to fail after their
    // effect lands, and an image element recording what its src is set to.
    const urls = [];
    class FakeImage {
        set src(v) { urls.push(String(v)); }
        get src() { return ""; }
    }
    let writeError = null;
    const fake = {};
    for (const name of ["existsSync", "readdirSync", "readFileSync",
                        "writeFileSync"]) {
        if (typeof real[name] === "function") fake[name] = real[name].bind(real);
    }
    fake.constants = real.constants;
    fake.promises = {};
    fake.writeFile = function (...args) {
        const callback = args[args.length - 1];
        real.writeFileSync(args[0], args[1]);
        callback(writeError);
    };
    fake.promises.writeFile = function (p, data) {
        return new Promise((resolve, reject) => {
            real.writeFileSync(p, data);
            if (writeError) reject(writeError); else resolve();
        });
    };

    const context = {
        require: (id) => id === "fs" ? fake : id === "path" ? path
                     : id === "url" ? url : id === "util" ? util : require(id),
        nw: { __dirname: root },
        location: { protocol: "chrome-extension:", host: "abc" },
        document: { baseURI: "chrome-extension://abc/" },
        HTMLImageElement: FakeImage,
        process, Buffer, URL, Promise, Symbol, Map, Set, JSON, console,
        globalThis: null,
    };
    context.globalThis = context;
    vm.createContext(context);
    vm.runInContext(source, context);

    (async () => {
        const result = {};
        // A Windows-style path that needs no case folding still goes back
        // with forward slashes, or it names no file at all.
        try {
            result.exactRead = fake.readFileSync(root + "\\img\\pictures\\b.png")
                .toString();
        } catch (error) {
            result.exactRead = "ERR:" + error.code;
        }
        // The same for a write: the file must land in the folder, not as a
        // literal save\new.sav beside it.
        fake.writeFileSync(root + "\\save\\new.sav", "NEW");
        result.writeLanded = real.existsSync(path.join(root, "save", "new.sav"));
        result.writeLiteral = real.existsSync(root + "\\save\\new.sav");
        // And for a URL: the resource is asked for again with forward
        // slashes, while a plain one stays exactly as given.
        const image = new context.HTMLImageElement();
        image.src = "img\\pictures\\b.png";
        result.urlExact = urls[urls.length - 1];
        image.src = "img/pictures/b.png";
        result.urlPlain = urls[urls.length - 1];
        image.src = "img\\Pictures\\B.png";
        result.urlFolded = urls[urls.length - 1];

        // A write that fails after its effect lands still drops the folders
        // it changed; the callback sees the same error, its throw included.
        writeError = new Error("partial write");
        try {
            fake.writeFile(path.join(root, "save", "NEW.sav"), "NEW",
                           function (error) {
                result.writeError = error && error.message;
                throw new Error("callback blew up");
            });
        } catch (error) {
            result.writeThrew = error.message;
        }
        writeError = null;
        try {
            result.afterErrorWrite =
                fake.readFileSync(path.join(root, "save", "New.SAV")).toString();
        } catch (error) {
            result.afterErrorWrite = "ERR:" + error.code;
        }

        // The promise form as well: the rejection is the caller's, and the
        // folders are dropped anyway.
        writeError = new Error("promise write failed");
        try {
            await fake.promises.writeFile(path.join(root, "save", "PROM.sav"),
                                          "PROM");
        } catch (error) {
            result.promiseError = error.message;
        }
        writeError = null;
        try {
            result.afterPromiseWrite =
                fake.readFileSync(path.join(root, "save", "Prom.SAV")).toString();
        } catch (error) {
            result.afterPromiseWrite = "ERR:" + error.code;
        }
        console.log(JSON.stringify(result));
    })().catch((error) => { console.error(error); process.exit(1); });
    """

    def run_harness(self):
        if not shutil.which("node"):
            self.skipTest("node is unavailable")
        harness = self.base / "harness.js"
        harness.write_text(self.HARNESS, encoding="utf-8")
        result = subprocess.run(["node", str(harness),
                                 str(repo_path("nwjs-casefold.js"))],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_windows_backslash_paths_are_normalized_first(self):
        got = self.run_harness()
        self.assertEqual(got["exactRead"], "PNGDATA")
        self.assertTrue(got["writeLanded"])
        self.assertFalse(got["writeLiteral"],
                         "the write made a literal save\\new.sav in the root")
        self.assertEqual(got["urlExact"],
                         "chrome-extension://abc/img/pictures/b.png")
        self.assertEqual(got["urlPlain"], "img/pictures/b.png")
        self.assertEqual(got["urlFolded"],
                         "chrome-extension://abc/img/pictures/b.png")

    def test_failed_async_calls_drop_the_folders_they_changed(self):
        got = self.run_harness()
        self.assertEqual(got["writeError"], "partial write")
        self.assertEqual(got["writeThrew"], "callback blew up")
        self.assertEqual(got["afterErrorWrite"], "NEW")
        self.assertEqual(got["promiseError"], "promise write failed")
        self.assertEqual(got["afterPromiseWrite"], "PROM")


class GodotPackTests(ScriptTestCase):
    """sandbox-godot-pack against packs built here, byte for byte."""

    def run_pack(self, folder):
        return subprocess.run([sys.executable, "-I", str(repo_path("sandbox-godot-pack")),
                               str(folder)], capture_output=True, text=True, timeout=30)

    def fields(self, folder):
        result = self.run_pack(folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def game(self, name):
        folder = self.base / name
        folder.mkdir()
        (folder / "Game.exe").write_bytes(b"MZ")
        return folder

    def test_each_pack_format_runs_with_a_separate_pack(self):
        for fmt in (1, 2, 3, 4):
            with self.subTest(fmt=fmt):
                folder = self.game(f"fmt{fmt}")
                (folder / "Game.pck").write_bytes(
                    godot_pack(fmt=fmt, files=[("res://project.binary", 0)]))
                fields = self.fields(folder)
                self.assertEqual(fields["name"], "Game")
                self.assertEqual(fields["exe"], "Game.exe")
                self.assertEqual(fields["pack"], "Game.pck")
                self.assertEqual(fields["version"], "4.2.2")
                self.assertEqual(fields["format"], str(fmt))
                self.assertNotIn("unsupported", fields)

    def test_pack_embedded_in_the_exe_is_found(self):
        folder = self.game("embedded")
        pack = godot_pack(version=(4, 7, 2), fmt=4,
                          files=[("res://project.binary", 0)])
        (folder / "Game.exe").write_bytes(
            b"MZ" + pack + struct.pack("<Q", len(pack)) + b"GDPC")
        fields = self.fields(folder)
        self.assertEqual(fields["pack"], "Game.exe")
        self.assertEqual(fields["version"], "4.7.2")
        self.assertEqual(fields["format"], "4")

    def user_dirs(self, settings, version=(4, 2, 2), fmt=2, file_flags=0):
        """user_windows and user_linux for a pack with these project settings."""
        name = "v" + "-".join(map(str, version)) + f"-{len(list(self.base.iterdir()))}"
        folder = self.game(name)
        contents = project_binary(settings) if isinstance(settings, list) else settings
        (folder / "Game.pck").write_bytes(godot_pack(
            version=version, fmt=fmt,
            files=[("res://main.tscn", 0, b"scene"),
                   ("res://project.binary", file_flags, contents)]))
        fields = self.fields(folder)
        return fields.get("user_windows"), fields.get("user_linux")

    def test_user_folder_follows_the_project_settings(self):
        name = ("application/config/name", "Quest Game")
        custom = ("application/config/use_custom_user_dir", True)

        def folder(value):
            return ("application/config/custom_user_dir_name", value)

        # By default below Godot/app_userdata, capitalised on Windows only.
        self.assertEqual(self.user_dirs([name]),
                         ("Godot/app_userdata/Quest Game", "godot/app_userdata/Quest Game"))
        self.assertEqual(self.user_dirs([name], version=(3, 6, 3), fmt=1),
                         ("Godot/app_userdata/Quest Game", "godot/app_userdata/Quest Game"))
        self.assertEqual(self.user_dirs([("application/config/name", "  ")]),
                         ("Godot/app_userdata/[unnamed project]",
                          "godot/app_userdata/[unnamed project]"))
        # A folder of its own: backslashes separate folders and characters
        # Windows refuses become dashes. Before 4.3 the Linux runtime keeps a
        # trailing period that Windows (and Wine) drop from a folder's name.
        odd = [name, custom, folder("Studio\\Quest: Two.")]
        for version, fmt in (((3, 6, 3), 1), ((4, 2, 2), 2)):
            with self.subTest(version=version):
                self.assertEqual(self.user_dirs(odd, version=version, fmt=fmt),
                                 ("Studio/Quest- Two", "Studio/Quest- Two."))
        for version, fmt in (((4, 3, 0), 2), ((4, 7, 2), 4)):
            with self.subTest(version=version):
                self.assertEqual(self.user_dirs(odd, version=version, fmt=fmt),
                                 ("Studio/Quest- Two", "Studio/Quest- Two"))
        # Without a folder name, the project's name; never above the data folder.
        self.assertEqual(self.user_dirs([name, custom]), ("Quest Game", "Quest Game"))
        self.assertEqual(self.user_dirs([name, custom, folder("../../x/./y")]),
                         ("-/-/x/y", "-/-/x/y"))
        self.assertEqual(self.user_dirs([("application/config/name", "a/..")]),
                         ("Godot/app_userdata/a-", "godot/app_userdata/a-.."))
        self.assertEqual(self.user_dirs([("application/config/name", "..")]),
                         ("Godot/app_userdata/twodots", "godot/app_userdata/twodots"))
        # Turned off, the folder name is not used.
        self.assertEqual(self.user_dirs([name, ("application/config/use_custom_user_dir", False),
                                         folder("Studio")]),
                         ("Godot/app_userdata/Quest Game", "godot/app_userdata/Quest Game"))

    def test_user_folder_overrides_for_each_system(self):
        name = ("application/config/name", "Quest")
        custom = ("application/config/use_custom_user_dir", True)
        key = "application/config/custom_user_dir_name"
        # Godot 4 takes the first override for a feature the runtime has.
        settings = [name, custom, (key, "Base"), (key + ".mobile", "Phone"),
                    (key + ".windows", "Win"), (key + ".pc", "Desktop"),
                    (key + ".linuxbsd", "Penguin")]
        self.assertEqual(self.user_dirs(settings), ("Win", "Desktop"))
        # Godot 3 applies each as it loads them: the last one wins.
        settings = [name, custom, (key, "Base"), (key + ".Windows", "Win"),
                    (key + ".X11", "Penguin")]
        self.assertEqual(self.user_dirs(settings, version=(3, 6, 3), fmt=1), ("Win", "Penguin"))
        settings = [name, custom, (key, "Base"), (key + ".Windows", "Win"), (key + ".pc", "Desktop")]
        self.assertEqual(self.user_dirs(settings, version=(3, 6, 3), fmt=1),
                         ("Desktop", "Desktop"))
        # The export's own feature tags count on both.
        settings = [("_custom_features", "demo,steam"), name, custom, (key, "Full"),
                    (key + ".demo", "Demo")]
        self.assertEqual(self.user_dirs(settings), ("Demo", "Demo"))

    def test_user_folder_left_out_when_unreadable(self):
        self.assertEqual(self.user_dirs(b"not a project"), (None, None))
        self.assertEqual(self.user_dirs(project_binary([("application/config/name", "Q")])[:20]),
                         (None, None))
        self.assertEqual(self.user_dirs([("application/config/name", "Line\nBreak")]),
                         (None, None))
        # Every character Python calls unprintable, not just ASCII's: NEL,
        # the line and paragraph separators, and DEL.
        for control in ("\x85", "\u2028", "\u2029", "\x7f"):
            with self.subTest(control=repr(control)):
                self.assertEqual(
                    self.user_dirs([("application/config/name", "Line" + control + "Break")]),
                    (None, None))
        folder = self.game("no-project")
        (folder / "Game.pck").write_bytes(godot_pack(files=[("res://main.tscn", 0, b"x")]))
        self.assertNotIn("user_windows", self.fields(folder))
        # An encrypted project.binary cannot be read; the pack is refused anyway.
        folder = self.game("encrypted-project")
        (folder / "Game.pck").write_bytes(godot_pack(files=[
            ("res://project.binary", 1, project_binary([("application/config/name", "Q")]))]))
        fields = self.fields(folder)
        self.assertEqual(fields["unsupported"], "encrypted")
        self.assertNotIn("user_windows", fields)

    def test_console_exe_is_never_the_game(self):
        folder = self.game("console")
        embedded = godot_pack(version=(4, 0, 0))
        (folder / "Game.console.exe").write_bytes(
            b"MZ" + embedded + struct.pack("<Q", len(embedded)) + b"GDPC")
        (folder / "Game.pck").write_bytes(godot_pack(version=(4, 2, 2)))
        fields = self.fields(folder)
        self.assertEqual(fields["exe"], "Game.exe")
        self.assertEqual(fields["version"], "4.2.2")
        (folder / "Game.exe").unlink()
        (folder / "Game.pck").unlink()
        result = self.run_pack(folder)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")

    def test_packs_the_runtime_cannot_run_say_why(self):
        cases = [
            ("encrypted directory", 2, 1, (), [], "encrypted"),
            ("encrypted file", 2, 0, (("res://a.txt", 1),), [], "encrypted"),
            ("gde script", 1, 0, (("res://a.gde", 0),), [], "encrypted"),
            ("C# file", 2, 0, (("res://Script.cs", 0),), [], "dotnet"),
            ("C# data folder", 2, 0, (), ["data_Game_windows_x86_64"], "dotnet"),
            ("extra DLL", 2, 0, (), [], "dll extra.dll"),
            ("unknown format", 9, 0, (), [], "format"),
            ("sparse bundle", 3, 4, (), [], "format"),
        ]
        for index, (label, fmt, flags, files, folders, reason) in enumerate(cases):
            with self.subTest(label):
                folder = self.game(f"case{index}")
                (folder / "Game.pck").write_bytes(
                    godot_pack(fmt=fmt, flags=flags, files=files))
                for name in folders:
                    (folder / name).mkdir()
                if label == "extra DLL":
                    (folder / "extra.dll").write_bytes(b"MZ")
                fields = self.fields(folder)
                self.assertEqual(fields["unsupported"], reason)
        # The graphics stack's DLLs are part of a normal export.
        folder = self.game("allowed-dlls")
        (folder / "Game.pck").write_bytes(godot_pack())
        for name in ("libEGL.dll", "libGLESv2.dll", "D3D12Core.dll",
                     "d3d12SDKLayers.dll", "dxil.dll"):
            (folder / name).write_bytes(b"MZ")
        self.assertNotIn("unsupported", self.fields(folder))

    GDNLIB = (b'[general]\n\nsingleton=false\n\n[entry]\n\n'
              b'Windows.64="res://addons/steam_api/win64/godot_steam_api.dll"\n'
              b'X11.64="res://addons/steam_api/x11/libgodot_steam_api.so"\n\n'
              b'[dependencies]\n\nWindows.64=[ "res://addons/steam_api/win64/steam_api64.dll" ]\n')
    GDEXTENSION = (b'[configuration]\nentry_symbol = "probe_init"\n\n'
                   b'[libraries]\nwindows.x86_64 = "res://bin/Probe.dll"\n')

    def extension_game(self, label, fmt, flags, embedded, contents, shipped):
        folder = self.game(label)
        path = "res://addons/steam_api/steam_api.gdnlib" if fmt == 1 else "res://probe.gdextension"
        files = [("res://project.binary", 0, b"binary"), (path, 0, contents),
                 ("res://addons/steam_api/steam_api.gdns", 0, b"[gd_resource]")]
        if embedded:
            exe = b"MZ" + b"\0" * 62
            pack = godot_pack(fmt=fmt, flags=flags, files=files, at=len(exe))
            (folder / "Game.exe").write_bytes(exe + pack + struct.pack("<Q", len(pack)) + b"GDPC")
        else:
            (folder / "Game.pck").write_bytes(godot_pack(fmt=fmt, flags=flags, files=files))
        for name in shipped:
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b"MZ")
        return self.fields(folder)

    def test_an_extension_counts_only_when_its_windows_library_ships(self):
        # Every way a file offset is counted: 3.x from the start of the file
        # holding the pack, 4.0-4.3 from an absolute base, 4.4 relative (flag
        # 2), 4.5 and later from the pack's start -- separate and embedded.
        layouts = [(1, 0), (2, 0), (2, 2), (3, 2), (4, 2)]
        for fmt, flags in layouts:
            contents = self.GDNLIB if fmt == 1 else self.GDEXTENSION
            library = "win64/STEAM_API64.DLL" if fmt == 1 else "bin/probe.dll"
            for embedded in (False, True):
                label = f"ext-{fmt}-{flags}-{int(embedded)}"
                with self.subTest(fmt=fmt, flags=flags, embedded=embedded):
                    # Shipped, in a subfolder and in another case: the game
                    # loads it under Proton, and the Linux runtime cannot.
                    fields = self.extension_game(label + "-shipped", fmt, flags, embedded,
                                                 contents, [library])
                    self.assertEqual(fields["unsupported"], "extension")
                    # Not shipped (a Steam wrapper left in a build made for
                    # elsewhere): it fails to load under Proton too.
                    fields = self.extension_game(label + "-absent", fmt, flags, embedded,
                                                 contents, [])
                    self.assertNotIn("unsupported", fields)

    def test_an_unreadable_extension_file_counts_as_shipped(self):
        cases = [
            ("binary", 2, 0, b"RSRC\0\0\0\0"),                 # no [entry]/[libraries]
            ("encrypted file", 2, 1, self.GDEXTENSION),
            ("huge", 2, 0, b"[libraries]\n" + b"#" * (1 << 17)),
        ]
        for label, fmt, file_flags, contents in cases:
            with self.subTest(label):
                folder = self.game("unreadable-" + label.replace(" ", "-"))
                (folder / "Game.pck").write_bytes(godot_pack(
                    fmt=fmt, files=[("res://x.gdextension", file_flags, contents)]))
                fields = self.fields(folder)
                self.assertIn(fields.get("unsupported"), ("extension", "encrypted"))
        # An offset past the end of the pack is not followed.
        folder = self.game("past-the-end")
        pack = bytearray(godot_pack(files=[("res://x.gdextension", 0, self.GDEXTENSION)]))
        pack = bytes(pack[:-len(self.GDEXTENSION)])
        (folder / "Game.pck").write_bytes(pack)
        self.assertEqual(self.fields(folder)["unsupported"], "extension")

    def test_extension_files_are_read_once_each_and_only_so_many(self):
        # A pack can list one extension file under any number of names, or
        # very many: each distinct one is read once, and past a limit the
        # pack counts as shipping one. Too many files in the folder to look
        # through count as shipping it, too.
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("godot_pack_tool", str(repo_path("sandbox-godot-pack")))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        tool = importlib.util.module_from_spec(spec)
        loader.exec_module(tool)
        reads = []
        real_read_at = tool.read_at
        tool.read_at = lambda fd, offset, size: reads.append(offset) or real_read_at(fd, offset, size)
        folder = self.game("many-extensions")
        block = self.GDEXTENSION + b"#" * (60000 - len(self.GDEXTENSION))
        (folder / "blob").write_bytes(block * 2)
        fd = os.open(folder / "blob", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        size = len(block) * 2
        same = [(0, len(block), 0)] * 25_000
        self.assertFalse(tool.extension_shipped(fd, size, 0, same, str(folder)))
        self.assertEqual(len(reads), 1)
        many = [(index, 100, 0) for index in range(tool.MAX_LIBRARIES + 1)]
        reads.clear()
        self.assertTrue(tool.extension_shipped(fd, size, 0, many, str(folder)))
        self.assertEqual(reads, [])
        crowded = self.base / "crowded"
        crowded.mkdir()
        for index in range(30):
            (crowded / f"f{index}").write_bytes(b"")
        self.assertIsNone(tool.shipped_files(str(crowded), limit=20))
        self.assertIsNotNone(tool.shipped_files(str(crowded), limit=40))
        # A folder it cannot read is no partial answer to build on.
        locked = self.base / "locked"
        (locked / "sub").mkdir(parents=True)
        (locked / "sub" / "hidden").write_bytes(b"")
        (locked / "sub").chmod(0)
        self.addCleanup((locked / "sub").chmod, 0o755)
        self.assertIsNone(tool.shipped_files(str(locked)))

    def test_a_truncated_directory_is_a_format_problem(self):
        folder = self.game("truncated")
        pack = godot_pack(files=[("res://project.binary", 0)])
        (folder / "Game.pck").write_bytes(pack[:-4])
        fields = self.fields(folder)
        self.assertEqual(fields["format"], "2")
        self.assertEqual(fields["unsupported"], "format")

    def test_non_godot_folders_exit_three(self):
        empty = self.base / "empty"
        empty.mkdir()
        result = self.run_pack(empty)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")
        wrong = self.game("wrong-magic")
        (wrong / "Game.pck").write_bytes(b"not a pack")
        result = self.run_pack(wrong)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stdout, "")


    def test_file_names_cannot_add_lines_of_their_own(self):
        # One key=value line per answer: a newline in a file name must not
        # start another, whose value would then win.
        folder = self.game("lines")
        (folder / "Game.pck").write_bytes(godot_pack(files=[("res://project.binary", 0)]))
        (folder / "a\nunsupported=\npack=..\nb.dll").write_bytes(b"MZ")
        (folder / "Evil\npack=...exe").write_bytes(b"MZ")
        (folder / "Evil\npack=...pck").write_bytes(godot_pack())
        result = self.run_pack(folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), len({line.split("=", 1)[0] for line in lines}), lines)
        fields = dict(line.split("=", 1) for line in lines)
        self.assertEqual(fields["pack"], "Game.pck")
        self.assertEqual(fields["unsupported"], "dll a?unsupported=?pack=..?b.dll")
        # Such a pair alone is not taken for an export at all.
        alone = self.base / "alone"
        alone.mkdir()
        (alone / "Evil\nx.exe").write_bytes(b"MZ")
        (alone / "Evil\nx.pck").write_bytes(godot_pack())
        self.assertEqual(self.run_pack(alone).returncode, 3)


class CompletionTests(ScriptTestCase):
    def setUp(self):
        super().setUp()
        self.home = self.base / "home"
        self.cwd = self.base / "cwd"
        (self.home / "game-sandboxes" / "mygame").mkdir(parents=True)
        (self.cwd / "-gamedir").mkdir(parents=True)
        (self.cwd / "-gamedir" / "-cmd").write_text("", encoding="utf-8")
        (self.cwd / "~otheruser" / "game" / "gamedata").mkdir(parents=True)
        (self.home / "game-sandboxes" / "mygame" / "gamedata").mkdir()

    def complete(self, file, command, *words, path=SAFE_PATH):
        script = f"""
            source {shlex.quote(str(ROOT / "completions" / file))}
            _init_completion() {{
                cur=${{COMP_WORDS[COMP_CWORD]}}
                prev=${{COMP_WORDS[COMP_CWORD-1]}}
                words=("${{COMP_WORDS[@]}}")
                cword=$COMP_CWORD
                split=false
                # The -s splitter: an --opt=value word is divided at the
                # first "=", prev keeping the option and cur the value.
                if [[ $cur == --?*=* ]]; then
                    prev=${{cur%%=*}}
                    cur=${{cur#*=}}
                    split=true
                fi
                return 0
            }}
            _filedir() {{
                local arg=${{1-}}
                if [[ $arg == -d ]]; then
                    COMPREPLY=($(compgen -d -- "$cur"))
                else
                    COMPREPLY=($(compgen -f -- "$cur"))
                fi
            }}
            COMP_WORDS=("$@")
            COMP_CWORD=$(( ${{#COMP_WORDS[@]}} - 1 ))
            COMP_LINE="${{COMP_WORDS[*]}}"; COMP_POINT=${{#COMP_LINE}}
            {command} "${{COMP_WORDS[COMP_CWORD]}}" "${{COMP_WORDS[COMP_CWORD-1]}}"
            if (( ${{#COMPREPLY[@]}} )); then
                printf '%s\\n' "${{COMPREPLY[@]}}"
            fi
        """
        result = subprocess.run(
            ["bash", "-c", script, "complete", *words],
            cwd=self.cwd,
            env={**os.environ, "HOME": str(self.home), "PATH": path},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def one_dir_cwd(self):
        """A cwd holding exactly one folder, for empty-word completions."""
        self.cwd = self.base / "cleancwd"
        (self.cwd / "gamedir1").mkdir(parents=True)

    def test_completion_init_receives_the_function_arguments(self):
        script = """
            _comp_initialize() { printf '%s\\n' "$@"; }
            source "$1"
            _sandbox_game_init alpha beta gamma
        """
        result = subprocess.run(
            ["bash", "-c", script, "init",
             str(ROOT / "completions/sandbox-game")],
            env={**os.environ, "PATH": SAFE_PATH}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["-s", "--", "alpha", "beta", "gamma"])

        script = """
            _init_completion() { printf '%s\\n' "$@"; }
            source "$1"
            _sandbox_game_init alpha beta gamma
        """
        result = subprocess.run(
            ["bash", "-c", script, "init",
             str(ROOT / "completions/sandbox-game")],
            env={**os.environ, "PATH": SAFE_PATH}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["-s", "alpha", "beta", "gamma"])

        record = self.base / "init.args"
        script = f"""
            _comp_initialize() {{
                printf '%s\\n' "$@" > {shlex.quote(str(record))}
                cur=${{COMP_WORDS[COMP_CWORD]}}
                prev=${{COMP_WORDS[COMP_CWORD-1]}}
                words=("${{COMP_WORDS[@]}}")
                cword=$COMP_CWORD
                return 0
            }}
            _filedir() {{ COMPREPLY=(); }}
            source "$1"
            COMP_WORDS=(sandbox-attach --na)
            COMP_CWORD=1
            _sandbox_attach sandbox-attach --na --name
            printf '%s\\n' "${{COMPREPLY[@]}}"
        """
        result = subprocess.run(
            ["bash", "-c", script, "init",
             str(ROOT / "completions/sandbox-attach")],
            env={**os.environ, "PATH": SAFE_PATH}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["--name"])
        self.assertEqual(record.read_text(encoding="utf-8").splitlines(),
                         ["-s", "--", "sandbox-attach", "--na", "--name"])

    def test_sandbox_game_respects_double_dash_and_space_only_options(self):
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--", "-"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--", "-g"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--", "-gamedir", "-"),
                         ["-cmd"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--delete=my"), [])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--reset-install=my"), [])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--remove-prefix=my"), [])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--delete", "my"),
                         ["mygame"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--reset-install", "my"),
                         ["mygame"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--remove-prefix", "my"),
                         ["mygame"])
        # --stop and --name do parse =NAME, so both spellings complete. The
        # -s split hands over cur=NAME alone, and that is all COMPREPLY may
        # carry: readline replaces only the value after "=".
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name=my"),
                         ["mygame"])

    def test_tilde_expansion_does_not_mangle_another_users_path(self):
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       "~/game-sandboxes/mygame", "g"),
                         ["gamedata/"])
        # A literal ~otheruser directory must not become $HOMEotheruser.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "~otheruser/game", "g"),
                         ["gamedata/"])

    def test_sandbox_attach_respects_double_dash_and_put_values(self):
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--", "-"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--exec", "--", "-g"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "x", "-g"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "-g"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "program", "-"),
                         ["-gamedir"])

        # --name=PREFIX split by -s sets prev=--name and cur=PREFIX with
        # skip=0.
        stubbin = self.base / "attach-bin"
        stubbin.mkdir()
        self.write_exec(stubbin / "sandbox-attach",
                        "#!/bin/bash\nprintf 'NAME PID\\nmygame 123\\nother 456\\n'\n")
        script = f"""
            source {shlex.quote(str(ROOT / "completions/sandbox-attach"))}
            _init_completion() {{
                cur=my
                prev=--name
                words=(sandbox-attach --name=my)
                cword=1
                split=true
                return 0
            }}
            _filedir() {{ COMPREPLY=(); }}
            _sandbox_attach sandbox-attach --name=my
            printf '%s\\n' "${{COMPREPLY[@]}}"
        """
        result = subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, "PATH": str(stubbin) + ":" + SAFE_PATH},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["mygame"])

    def test_finished_option_value_completes_the_next_word(self):
        # A finished --opt=val word is not an option waiting for its value:
        # the word after it is GAMEDIR or another option, never the same
        # option's values again.
        self.one_dir_cwd()
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--gamescope=-f", ""),
                         ["gamedir1"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--x11-backend=satellite", ""),
                         ["gamedir1"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--env=A=1", ""),
                         ["gamedir1"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name=foo", ""),
                         ["gamedir1"])
        # GAMEDIR after plain options as well.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--wayland", "--mangohud", ""),
                         ["gamedir1"])
        # --name=foo --<TAB> completes the -- flags, not --name's values.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name=foo", "--"),
                         ["--wayland", "--wayland-x11", "--x11-backend", "--x11-exe",
                          "--gamescope", "--host-x11", "--headless", "--proton",
                          "--mod-loaders", "--steam", "--hide-tray", "--gamescope-frames", "--mkxp",
                          "--nwjs-version", "--pgmmv", "--renpy", "--godot", "--kiri", "--dotnet", "--with-proton",
                          "--net", "--allow-lan", "--lan", "--mac-vendor", "--hosts",
                          "--add-host", "--hosts-writable", "--ro", "--ro-folder", "--require",
                          "--name", "--env", "--mangohud", "--hdr", "--virtual-gpu", "--gvisor", "--microvm", "--vm-memory", "--vm-cpus", "--discord", "--discord-app-id", "--list", "--stop",
                          "--stop-all", "--reset-install", "--remove-prefix", "--delete", "--print-name",
                          "--list-proton", "--list-nwjs", "--check", "--help"])

    def test_split_option_value_completes_the_value_alone(self):
        # With the -s split, readline replaces only the value after "=",
        # so COMPREPLY must carry the value alone; offering --name=... again
        # would insert --name=--name=mygame.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name=my"),
                         ["mygame"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name="),
                         ["mygame"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--x11-backend=sat"),
                         ["satellite"])
        # The space-separated spelling completes the same value whole.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name", "my"),
                         ["mygame"])

    def test_split_option_value_completes_host_paths(self):
        # --proton=DIR and --nwjs-version=DIR take a path as their value;
        # with the word split, the value alone names it.
        pa_dir = self.base / "pa-dir"
        pa_dir.mkdir()
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", f"--proton={self.base}/pa"),
                         [str(pa_dir)])
        nwjs_dir = self.base / "nwjs-dir"
        nwjs_dir.mkdir()
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       f"--nwjs-version={self.base}/nw"),
                         [str(nwjs_dir)])
        godot_dir = self.base / "godot-dir"
        godot_dir.mkdir()
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       f"--godot={self.base}/god"),
                         [str(godot_dir)])
        # --godot=RUNTIME also takes a runtime file, not only a folder.
        runtime = self.base / "Godot_v4.3-stable_linux.x86_64"
        runtime.write_text("", encoding="utf-8")
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       f"--godot={self.base}/Godot_v4"),
                         [str(runtime)])
        # --kiri=RUNTIME takes the krkrsdl3 file.
        krkr = self.base / "krkrsdl3"
        krkr.write_text("", encoding="utf-8")
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", f"--kiri={self.base}/krkr"),
                         [str(krkr)])
        # After a space the next word is the game folder, or another option.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--godot", "--headl"),
                         ["--headless"])
        # A path value that names nothing completes no runner either.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--proton=/path"),
                         [])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--nwjs-version=/path"),
                         [])

    def test_was_split_spelling_of_the_split_flag(self):
        # bash-completion 2.12 renamed _init_completion to _comp_initialize
        # and the split flag to was_split, set to "set".
        script = f"""
            source {shlex.quote(str(ROOT / "completions/sandbox-game"))}
            _comp_initialize() {{
                cur=my
                prev=--name
                words=(sandbox-game --name=my)
                cword=1
                was_split=set
                return 0
            }}
            _filedir() {{ COMPREPLY=(); }}
            _sandbox_game sandbox-game --name=my
            printf '%s\\n' "${{COMPREPLY[@]}}"
        """
        result = subprocess.run(
            ["bash", "-c", script],
            env={**os.environ, "HOME": str(self.home), "PATH": SAFE_PATH},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["mygame"])

    def test_earlier_option_equals_does_not_poison_a_later_one(self):
        # An --opt=val earlier in the line must not make a later
        # space-separated --opt <TAB> look like the = spelling again.
        self.one_dir_cwd()
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       "--gamescope=-f", "--gamescope", ""),
                         ["gamedir1"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       "--delete=x", "--delete", ""),
                         ["mygame"])

    def test_inside_completion_dequotes_the_typed_word(self):
        # After the first Tab inserts "sub\ dir/", the second Tab must look
        # up "sub dir/" or it finds nothing to list.
        game = self.base / "game"
        sub = game / "sub dir"
        sub.mkdir(parents=True)
        (sub / "file").write_text("", encoding="utf-8")
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", str(game), "sub\\ dir/"),
                         ["sub dir/file"])

    def test_put_takes_two_files_and_eats_option_shaped_words(self):
        # --put swallows the two words after it as FILE and DEST, whatever
        # they look like: --name after --put is its FILE, not the sandbox
        # list, and nothing comes after DEST.
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "--name", "-"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "--name", "my"),
                         [])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "-g"),
                         ["-gamedir"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "x", "y", ""),
                         [])

    def test_attach_names_and_options_are_completed_as_data(self):
        # A sandbox name is only ever a name: the candidates are read as
        # data, never as a wordlist for compgen -W, which would expand a
        # command substitution in a name it was given.
        stubbin = self.base / "attach-bin"
        stubbin.mkdir()
        gotcha = self.base / "gotcha"
        crafted = f"$(id>{shlex.quote(str(gotcha))})"
        self.write_exec(stubbin / "sandbox-attach",
                        "#!/bin/bash\n"
                        "printf 'NAME PID\\n'\n"
                        f"printf '%s\\n' 'mygame 123' "
                        f"{shlex.quote(crafted + ' 456')} '* 789'\n")
        path = str(stubbin) + ":" + SAFE_PATH
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--name", "", path=path),
                         ["mygame", crafted, "*"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--name", "my", path=path),
                         ["mygame"])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "-", path=path),
                         ["--name", "--list", "--shell", "--exec", "--put", "--help"])
        self.assertFalse(gotcha.exists(),
                         "a command substitution in a sandbox name ran on Tab")


class RealBashCompletionTests(ScriptTestCase):
    """The completions driven by bash-completion itself: its -s splitter
    divides an --opt=value word, so only the value may be offered.

    Skipped unless /usr/share/bash-completion/bash_completion exists or
    SANDBOX_BASH_COMPLETION names one; any unpacked release works for the
    latter.
    """

    def setUp(self):
        super().setUp()
        completion = os.environ.get(
            "SANDBOX_BASH_COMPLETION",
            "/usr/share/bash-completion/bash_completion")
        if not Path(completion).is_file():
            self.skipTest(f"no bash-completion at {completion}")
        self.bash_completion = completion
        self.home = self.base / "home"
        self.cwd = self.base / "cwd"
        (self.home / "game-sandboxes" / "mygame").mkdir(parents=True)
        (self.cwd / "-gamedir").mkdir(parents=True)

    def complete(self, file, command, *words, path=SAFE_PATH):
        script = f"""
            source {shlex.quote(str(self.bash_completion))}
            source {shlex.quote(str(ROOT / "completions" / file))}
            COMP_WORDS=("$@")
            COMP_CWORD=$(( ${{#COMP_WORDS[@]}} - 1 ))
            COMP_LINE="${{COMP_WORDS[*]}}"; COMP_POINT=${{#COMP_LINE}}
            # As complete -F calls it: the command, the word being completed
            # and the one before, so a cur beginning with "-" is not read as
            # one of _init_completion's own options.
            {command} "${{COMP_WORDS[0]}}" "${{COMP_WORDS[COMP_CWORD]}}" "${{COMP_WORDS[COMP_CWORD-1]}}"
            if (( ${{#COMPREPLY[@]}} )); then
                printf '%s\\n' "${{COMPREPLY[@]}}"
            fi
        """
        result = subprocess.run(
            ["bash", "-c", script, "complete", *words],
            cwd=self.cwd,
            env={**os.environ, "HOME": str(self.home), "PATH": path},
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_option_value_is_completed_alone(self):
        # readline has "=" among its word breaks, so it replaces only the
        # value: the option must not be offered a second time.
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name=my"),
                         ["mygame"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--x11-backend=sat"),
                         ["satellite"])

    def test_finished_option_value_word_starts_a_new_argument(self):
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--name=foo", "--na"),
                         ["--name"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game",
                                       "--gamescope=-f", "--gamescope", "--way"),
                         ["--wayland", "--wayland-x11"])
        self.assertEqual(self.complete("sandbox-game", "_sandbox_game",
                                       "sandbox-game", "--delete=x", "--delete", ""),
                         ["mygame"])

    def test_attach_values_through_the_real_splitter(self):
        stubbin = self.base / "attach-bin"
        stubbin.mkdir()
        self.write_exec(stubbin / "sandbox-attach",
                        "#!/bin/bash\nprintf 'NAME PID\\nmygame 123\\n'")
        path = str(stubbin) + ":" + SAFE_PATH
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--name=m", path=path),
                         ["mygame"])
        # --put takes the two words after it as FILE and DEST, --name among
        # them: the sandbox list is not what it wants there, and nothing at
        # all comes after DEST.
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "--name", "my",
                                       path=path),
                         [])
        self.assertEqual(self.complete("sandbox-attach", "_sandbox_attach",
                                       "sandbox-attach", "--put", "x", "y", "",
                                       path=path),
                         [])


class SharedLibTests(ScriptTestCase):
    """sandbox-game-lib, sourced as the scripts that share it source it."""

    def lib(self, body, *args, cwd=None, env=None):
        script = f'. {shlex.quote(str(repo_path("sandbox-game-lib")))}\n' + body
        return subprocess.run(["bash", "-c", script, "lib", *args], cwd=cwd,
                              env=env or {**os.environ, "HOME": str(self.base)},
                              capture_output=True, text=True, timeout=30)

    def bound(self, home, *argv):
        result = subprocess.run(
            ["bash", "-c", '. "$1"; shift; bound_capture "$@"; printf %s "$BOUND"',
             "bound", str(repo_path("sandbox-game-lib")), *argv],
            env={**os.environ, "HOME": str(home), "PATH": SAFE_PATH},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_bound_capture_stops_where_the_command_starts(self):
        home = self.base / "home"
        victim = home / "game-sandboxes" / "victim" / "home"
        victim.mkdir(parents=True)
        mine = home / "game-sandboxes" / "mine" / "home"
        mine.mkdir(parents=True)
        # A bwrap without -- whose command binds one of our captures is not
        # one of our sandboxes: from the command on, the arguments are the
        # game's, and a --bind there may name anything at all.
        self.assertEqual(self.bound(home, "bwrap", "/usr/bin/tool",
                                    "--bind", str(victim), "/x"), "")
        self.assertEqual(self.bound(home, "bwrap", "--ro-bind", "/usr", "/usr",
                                    "/usr/bin/tool", "--bind", str(victim), "/x"), "")
        # An option bwrap does not know ends the scan at the word after it,
        # as sandbox-uid's sources() treats one.
        self.assertEqual(self.bound(home, "bwrap", "--unknown", "value",
                                    "--bind", str(victim), "/x"), "")
        # What bwrap itself binds still names the sandbox, and -- still ends
        # its options, a "--" an option's value not among them.
        self.assertEqual(self.bound(home, "bwrap", "--bind", str(mine), "/home"), "mine")
        self.assertEqual(self.bound(home, "bwrap", "--bind", str(mine), "/home", "--",
                                    "--bind", str(victim), "/x"), "mine")
        self.assertEqual(self.bound(home, "bwrap", "--setenv", "KEY", "--",
                                    "--bind", str(mine), "/x"), "mine")

    def test_discord_preferences_become_flags(self):
        # discord=detect|full passes --discord on, with its application ID
        # when it has one; off, a missing key and a value sandbox-game
        # would refuse all pass nothing, the ID included.
        home = self.base / "home"
        config = home / ".config" / "sandbox-game" / "games"
        config.mkdir(parents=True)
        game = self.base / "game"
        game.mkdir()
        env = {**os.environ, "HOME": str(home),
               "XDG_CONFIG_HOME": str(home / ".config"), "PATH": SAFE_PATH}

        def flags(text):
            (config / "game").write_text(text, encoding="utf-8")
            result = self.lib(
                'NAME=game GAMEDIR="$1" APPDIR="" PROTON=0 MKXP=0 PGMMV=0 ALLOW_MANGOHUD=0\n'
                'pref_flags\nprintf "%s\\0" "${FLAG[@]}"\n', str(game), env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.split("\0")[:-1]

        def value(got, option):
            return got[got.index(option) + 1] if option in got else None

        app_id = "123456789012345678"
        got = flags(f"discord=detect\ndiscord_app_id={app_id}\n")
        self.assertEqual(value(got, "--discord"), "detect")
        self.assertEqual(value(got, "--discord-app-id"), app_id)
        got = flags("discord=full\n")
        self.assertEqual(value(got, "--discord"), "full")
        self.assertNotIn("--discord-app-id", got)
        for text in (f"discord=off\ndiscord_app_id={app_id}\n",
                     f"discord=whenever\ndiscord_app_id={app_id}\n", ""):
            with self.subTest(text=text):
                got = flags(text)
                self.assertNotIn("--discord", got)
                self.assertNotIn("--discord-app-id", got)

    def test_find_call_sites_take_folders_named_like_predicates(self):
        # find's -- ends only its options, never its predicates: a game folder
        # beginning with "-" (or named "!") used to fail the search silently.
        for name in ("-MyGame", "!"):
            with self.subTest(name=name):
                game = self.base / name
                arch = game / "lib" / f"linux-{os.uname().machine}"
                (game / "renpy").mkdir(parents=True)
                arch.mkdir(parents=True)
                (game / "Start.sh").write_text("", encoding="utf-8")
                (game / "Game.rgss3a").write_text("", encoding="utf-8")
                (game / "Game.exe").write_bytes(b"MZ")
                (arch / "librenpython.so").write_text(
                    "SDL X11 video driver", encoding="utf-8")
                result = self.lib(
                    'printf "scripts: %s\\n" "$(native_scripts "$1")"\n'
                    'printf "exes: %s\\n" "$(find_exes "$1" | cut -f2)"\n'
                    'is_rgss "$1" && echo "rgss: yes"\n'
                    'has_windows_exe "$1" && echo "exe: yes"\n'
                    'renpy_without_wayland "$1" && echo "renpy-x11: yes"\n'
                    'printf "abs: %s\\n" "$(native_scripts "$2")"\n',
                    name, str(game), cwd=self.base)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    f"scripts: ./{name}/Start.sh",
                    f"exes: ./{name}/Game.exe",
                    "rgss: yes",
                    "exe: yes",
                    "renpy-x11: yes",
                    f"abs: {game}/Start.sh",
                ])

    def test_renpy_windows_release_finds_the_sdk_of_its_version(self):
        game = self.base / "-Novel"
        for folder in ("renpy", "game", "lib/py2-windows-x86_64"):
            (game / folder).mkdir(parents=True)
        (game / "Novel.py").write_text("")
        (game / "NOVEL.EXE").write_bytes(b"MZ")
        (game / "Novel-32.exe").write_bytes(b"MZ")
        (game / "renpy" / "vc_version.py").write_text("version = u'7.8.7.25031702'\n")
        share = self.base / ".local" / "share"
        def sdk(folder, version):
            root = share / folder
            (root / "renpy").mkdir(parents=True)
            (root / "lib" / f"py2-linux-{os.uname().machine}").mkdir(parents=True)
            (root / "lib" / f"py2-linux-{os.uname().machine}" / "renpy").write_text("")
            (root / "renpy.sh").write_text("")
            (root / "renpy" / "vc_version.py").write_text(f"version = u'{version}'\n")
        sdk("renpy-7.8.6-sdk", "7.8.6.24120101")
        sdk("renpy-7.8.7-a", "7.8.7.25010101")   # the same release, another build
        sdk("renpy-7.8.7-sdk", "7.8.7.25031702")
        body = ('printf "version: %s\\n" "$(renpy_version "$1")"\n'
                'printf "name: %s\\n" "$(renpy_name "$1")"\n'
                'printf "exe: %s\\n" "$(renpy_exe "$1")"\n'
                'renpy_windows_only "$1" && echo "windows only: yes"\n'
                'printf "sdk: %s\\n" "$(renpy_sdk_for "$1")"\n'
                'R_APPDIR=; R_GAMEDIR=$1; game_engine "$1" auto; echo "engine: $R_ENGINE"\n')
        result = self.lib(body, "-Novel", cwd=self.base)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "version: 7.8.7.25031702", "name: Novel", "exe: NOVEL.EXE",
            "windows only: yes", f"sdk: {share}/renpy-7.8.7-sdk", "engine: native"])
        # Before 7.4 the version is in renpy/__init__.py; only the release
        # is known, and any build of it will do.
        (game / "renpy" / "vc_version.py").write_text("vc_version = 6064\n")
        (game / "renpy" / "__init__.py").write_text("version_tuple = (7, 8, 7, vc_version)\n")
        result = self.lib(body, str(game))
        self.assertIn("version: 7.8.7", result.stdout.splitlines())
        self.assertIn(f"sdk: {share}/renpy-7.8.7-a", result.stdout.splitlines())
        # Without a version, or with a Linux runtime of its own, it is not one.
        for change in ("version", "linux"):
            with self.subTest(change=change):
                if change == "version":
                    (game / "renpy" / "__init__.py").write_text("")
                else:
                    (game / "renpy" / "__init__.py").write_text("version_tuple = (7, 8, 7, 1)\n")
                    (game / "lib" / f"py2-linux-{os.uname().machine}").mkdir()
                result = self.lib(body, str(game))
                self.assertNotIn("windows only: yes", result.stdout)
                self.assertIn("engine: proton", result.stdout)

    def test_godot_runtimes_are_found_and_ranked(self):
        home = self.base / "home"
        share = home / ".local" / "share"
        opt = home / ".local" / "opt"
        arch = os.uname().machine
        four = "linux_release.arm64" if arch in ("aarch64", "arm64") else "linux_release.x86_64"
        three = ("linux_x11_arm64_release" if arch in ("aarch64", "arm64")
                 else "linux_x11_64_release")
        editor_suffix = "linux.arm64" if arch in ("aarch64", "arm64") else "linux.x86_64"
        env = {**os.environ, "HOME": str(home), "XDG_DATA_HOME": str(share),
               "PATH": SAFE_PATH}

        def template(root, folder, version, name, executable=True):
            directory = root / folder
            directory.mkdir(parents=True)
            (directory / "version.txt").write_text(version + "\n")
            runtime = directory / name
            runtime.write_text("#!/bin/sh\n")
            if executable:
                runtime.chmod(0o755)
            return directory

        def editor(folder, version, status="stable", executable=True):
            directory = opt / folder
            directory.mkdir(parents=True)
            runtime = directory / f"Godot_v{version}-{status}_{editor_suffix}"
            runtime.write_text("#!/bin/sh\n")
            if executable:
                runtime.chmod(0o755)
            return runtime

        templates = share / "godot" / "export_templates"
        stable = template(templates, "4.3.stable", "4.3.stable", four)
        template(templates, "4.3.stable.mono", "4.3.stable.mono", four)
        template(templates, "4.4.stable", "4.4.stable", four, executable=False)
        old = template(share / "godot" / "templates", "3.6.stable", "3.6.stable", three)
        editor("godot-4.1.3", "4.1.3")
        result = self.lib('godot_runtimes\n'
                          'printf "find43: %s\\n" "$(find_godot_runtime 4.3.0)"\n'
                          'printf "find41: %s\\n" "$(find_godot_runtime 4.1.3)"\n'
                          'printf "find99: %s\\n" "$(find_godot_runtime 9.9.9 || true)"\n',
                          env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(set(lines[:3]), {
            f"4.3.0\ttemplate\t{stable / four}",
            f"3.6.0\ttemplate\t{old / three}",
            f"4.1.3\teditor\t{opt / 'godot-4.1.3' / f'Godot_v4.1.3-stable_{editor_suffix}'}",
        })
        self.assertIn(f"find43: {stable / four}", lines)
        self.assertEqual(lines[-1], "find99: ")

        # Stable before another status, a template before an editor.
        stable_editor = editor("godot-4.3", "4.3")
        # The same 4.4.1 as the editor: a template, but a release candidate.
        template(templates, "4.4.1.rc1", "4.4.1.rc1", four)
        stable_new = editor("godot-4.4", "4.4.1")
        result = self.lib('printf "find43: %s\\n" "$(find_godot_runtime 4.3.0)"\n'
                          'printf "find44: %s\\n" "$(find_godot_runtime 4.4.1)"\n',
                          env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            f"find43: {stable / four}",        # a template beats a stable editor
            f"find44: {stable_new}",           # stable beats an rc template
        ])
        self.assertNotEqual(str(stable / four), str(stable_editor))
        rc = template(templates, "4.5.rc1", "4.5.rc1", four)
        result = self.lib('printf "%s\\n" "$(find_godot_runtime 4.5.0)"', env=env)
        self.assertEqual(result.stdout.strip(), str(rc / four))

    def test_godot_runtime_file_and_version_look_in_templates(self):
        home = self.base / "home"
        directory = home / "godot-custom" / "templates"
        directory.mkdir(parents=True)
        (directory / "version.txt").write_text("4.2.2.stable\n")
        name = "linux_release.arm64" if os.uname().machine in ("aarch64", "arm64") \
            else "linux_release.x86_64"
        runtime = directory / name
        runtime.write_text("#!/bin/sh\n")
        runtime.chmod(0o755)
        env = {**os.environ, "HOME": str(home), "PATH": SAFE_PATH}
        result = self.lib('printf "file: %s\\nversion: %s\\n" '
                          '"$(godot_runtime_file "$1")" "$(godot_runtime_version "$1")"',
                          str(home / "godot-custom"), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"file: {runtime}\nversion: 4.2.2\n")

    def test_godot_library_helpers_and_a_dash_named_folder(self):
        home = self.base / "home"
        share = home / ".local" / "share"
        arch = os.uname().machine
        four = "linux_release.arm64" if arch in ("aarch64", "arm64") else "linux_release.x86_64"
        three = ("linux_x11_arm64_release" if arch in ("aarch64", "arm64")
                 else "linux_x11_64_release")
        game = self.base / "-Name"
        game.mkdir()
        (game / "Name.exe").write_bytes(b"MZ")

        def runtime(version):
            parts = version.split(".")
            release = ".".join(parts[:2] + ([parts[2]] if parts[2] != "0" else []))
            tree = "templates" if parts[0] == "3" else "export_templates"
            directory = share / "godot" / tree / f"{release}.stable"
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "version.txt").write_text(release + ".stable\n")
            name = three if parts[0] == "3" else four
            path = directory / name
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)

        def pack(version):
            major, minor, patch = (int(part) for part in version.split("."))
            (game / "Name.pck").write_bytes(godot_pack((major, minor, patch)))

        env = {**os.environ, "HOME": str(home), "XDG_DATA_HOME": str(share),
               "PATH": SAFE_PATH}
        body = ('godot_info "$1"\n'
                'printf "name=%s version=%s unsupported=%s\\n" "$R_GODOT_NAME" "$R_GODOT_VERSION" "$R_GODOT_UNSUPPORTED"\n'
                'godot_windows_only "$1" && echo "windows=yes"\n'
                'godot_supported "$1" && echo "supported=yes"\n'
                'godot_native "$1" && echo "native=yes"\n'
                'godot_without_wayland "$1" && echo "x11-only=yes"\n'
                'R_APPDIR=; R_GAMEDIR="$1"; game_engine "$1" auto; echo "engine=$R_ENGINE"\n'
                'printf "release=%s/%s/%s\\n" "$(godot_release 3.6.0)" "$(godot_release 4.3.0)" "$(godot_release 4.4.1)"\n')
        pack("4.2.2")
        runtime("4.2.2")
        result = self.lib(body, "-Name", cwd=self.base, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "name=Name version=4.2.2 unsupported=", "windows=yes", "supported=yes",
            "native=yes", "x11-only=yes", "engine=native", "release=3.6/4.3/4.4.1"])
        pack("4.3.0")
        runtime("4.3.0")
        result = self.lib(body, "-Name", cwd=self.base, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("name=Name version=4.3.0 unsupported=", result.stdout)
        self.assertNotIn("x11-only=yes", result.stdout)
        self.assertIn("engine=native", result.stdout)
        pack("3.6.0")
        runtime("3.6.0")
        result = self.lib(body, "-Name", cwd=self.base, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("x11-only=yes", result.stdout)
        # Extra Windows DLLs are still a Windows-only export, but Proton's.
        (game / "extra.dll").write_bytes(b"MZ")
        result = self.lib(body, "-Name", cwd=self.base, env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("unsupported=dll extra.dll", result.stdout)
        self.assertNotIn("supported=yes", result.stdout)
        self.assertIn("windows=yes", result.stdout)
        self.assertIn("engine=proton", result.stdout)

    def test_godot_info_takes_only_answers_that_look_right(self):
        # What sandbox-godot-pack says comes from the game's own files: a
        # second line for a key, a version that is not digits, or a name or
        # user folder that leaves its place means no answer at all -- and
        # nothing of it is ever evaluated.
        game = self.base / "game"
        game.mkdir()
        (game / "Game.exe").write_bytes(b"MZ")
        (game / "Game.pck").write_bytes(godot_pack())
        proof = self.base / "PROOF"
        runtime = self.write_exec(self.base / "runtime", "#!/bin/sh\n")
        fake = self.base / "fake-pack"
        good = "name=Game\nexe=Game.exe\npack=Game.pck\nversion=4.2.2\nformat=2\n"
        cases = {
            "duplicate": good + "pack=..\n",
            "unsupported twice": good + "unsupported=dll x.dll\nunsupported=\n",
            "version": good.replace("4.2.2", f"4+x[$(touch {proof})].2.1"),
            "glob": good.replace("4.2.2", "*"),
            "pack up": good.replace("pack=Game.pck", "pack=.."),
            "pack elsewhere": good.replace("pack=Game.pck", "pack=leak"),
            "name": good.replace("name=Game", "name=../Game"),
            "user up": good + "user_windows=Godot\nuser_linux=..\n",
            "user deep": good + "user_windows=Godot\nuser_linux=a/../../b\n",
            "user absolute": good + "user_windows=/etc\nuser_linux=x\n",
            "empty key": good + "=value\n",
            "key characters": good + "user-linux=x\n",
        }
        env = {**os.environ, "HOME": str(self.base / "home"), "PATH": SAFE_PATH,
               "SANDBOX_GODOT_PACK": str(fake), "GODOT_RUNTIME": str(runtime)}
        body = ('godot_info "$1"; echo "info=$? version=$R_GODOT_VERSION pack=$R_GODOT_PACK"\n'
                'godot_without_wayland "$1"; echo "x11-only=$?"\n'
                'printf "release=%s\\n" "$(godot_release "*")"\n')
        for label, output in cases.items():
            with self.subTest(label):
                fake.write_text(f"import sys\nsys.stdout.write({output!r})\n")
                result = self.lib(body, str(game), cwd=self.base, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("info=1 version= pack=\n", result.stdout)
                self.assertIn("x11-only=1", result.stdout)
                self.assertIn("release=*.0\n", result.stdout)
                self.assertNotIn("bad array subscript", result.stderr)
                self.assertFalse(proof.exists())
        fake.write_text(f"import sys\nsys.stdout.write({good!r} + 'user_windows=A b/C.\\nuser_linux=a=b/C.\\n')\n")
        result = self.lib('godot_info "$1"; echo "$?|$R_GODOT_PACK|$R_GODOT_USER_LINUX"',
                          str(game), env=env)
        self.assertEqual(result.stdout, "0|Game.pck|a=b/C.\n", result.stderr)

    def test_renpy_version_reads_only_a_little_of_regular_files(self):
        # The game's renpy/vc_version.py is read on the host: a link to
        # /dev/zero, a FIFO or a huge file must not hang or fill memory.
        game = self.base / "novel"
        (game / "renpy").mkdir(parents=True)
        (game / "game").mkdir()
        version = game / "renpy" / "vc_version.py"
        cases = {
            "zero": lambda: version.symlink_to("/dev/zero"),
            "fifo": lambda: os.mkfifo(version),
            "huge": lambda: version.write_bytes(b"x" * (8 << 20) + b"\nversion = '8.3.7.1'\n"),
        }
        for label, make in cases.items():
            with self.subTest(label):
                if version.exists() or version.is_symlink():
                    version.unlink()
                make()
                # Capped: should this regress, the old sed would take all
                # the memory it can get reading /dev/zero.
                result = self.lib('ulimit -v 262144; renpy_version "$1"; echo "rc=$?"', str(game))
                self.assertEqual(result.stdout, "rc=1\n", result.stderr)
        version.unlink()
        version.write_text("version = '8.3.7.1'\n")
        self.assertEqual(self.lib('renpy_version "$1"', str(game)).stdout, "8.3.7.1\n")
        (game / "renpy").rename(game / "real")
        (game / "renpy").symlink_to("real")
        self.assertEqual(self.lib('renpy_version "$1"; echo "rc=$?"', str(game)).stdout, "rc=1\n")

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
            self.fail(f"the library did not stop within {timeout}s")
        return subprocess.CompletedProcess(process.args, process.returncode, out, err)

    def test_renpy_without_wayland_refuses_a_linked_library_folder(self):
        arch = f"py3-linux-{os.uname().machine}"
        outside = self.base / "outside"
        (outside / arch).mkdir(parents=True)
        (outside / arch / "librenpython.so").write_bytes(b"SDL X11 video driver")
        game = self.base / "novel"
        (game / "renpy").mkdir(parents=True)
        (game / "game").mkdir()
        (game / "lib").symlink_to(outside, target_is_directory=True)
        self.assertEqual(
            self.lib('renpy_without_wayland "$1" && echo yes || echo no', str(game)).stdout,
            "no\n")
        # The arch folder itself may be the link instead.
        (game / "lib").unlink()
        (game / "lib").mkdir()
        (game / "lib" / arch).symlink_to(outside / arch, target_is_directory=True)
        self.assertEqual(
            self.lib('renpy_without_wayland "$1" && echo yes || echo no', str(game)).stdout,
            "no\n")

    def test_renpy_without_wayland_takes_a_newline_in_a_file_name_as_a_name(self):
        # Split at newlines, "a\n-r\n.\nfoo.so" would become grep's -r and a
        # "." operand, scanning the working folder for the Wayland name.
        arch = self.base / "novel" / "lib" / f"py3-linux-{os.uname().machine}"
        arch.mkdir(parents=True)
        (self.base / "novel" / "renpy").mkdir()
        (arch / "a\n-r\n.\nfoo.so").write_bytes(b"SDL X11 video driver")
        cwd = self.base / "cwd"
        cwd.mkdir()
        (cwd / "secret").write_bytes(b"SDL Wayland video driver")
        self.assertEqual(
            self.lib('renpy_without_wayland "$1" && echo yes || echo no',
                     str(self.base / "novel"), cwd=cwd).stdout,
            "yes\n")

    def test_renpy_without_wayland_reads_only_a_budget_from_a_sparse_object(self):
        # The X11 name sits past the per-file cap: a bounded read cannot see
        # it, and the 2 GiB sparse file costs neither memory nor a long wait.
        arch = self.base / "novel" / "lib" / f"py3-linux-{os.uname().machine}"
        arch.mkdir(parents=True)
        (self.base / "novel" / "renpy").mkdir()
        big = arch / "big.so"
        with open(big, "wb") as out:
            out.write(b"x")
            out.seek(80 << 20)
            out.write(b"\nSDL X11 video driver\n")
            out.truncate(2 << 30)
        started = time.monotonic()
        result = self.lib_capped('renpy_without_wayland "$1" && echo yes || echo no',
                                 str(self.base / "novel"), timeout=8)
        elapsed = time.monotonic() - started
        self.assertEqual(result.stdout, "no\n", result.stderr)
        self.assertNotIn("memory", result.stderr.lower())
        self.assertLess(elapsed, 4)

    def test_uid_helper_resolves_in_checkout_layout(self):
        home = self.base / "empty-home"
        home.mkdir()
        result = subprocess.run(
            ["bash", "-c", '. "$1"; printf "%s\\n" "$SANDBOX_UID_HELPER"', "lib",
             str(repo_path("sandbox-game-lib"))],
            env={**os.environ, "HOME": str(home), "PATH": SAFE_PATH},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(repo_path("sandbox-uid")))

    def test_stale_root_satellite_does_not_shadow_installed_helper(self):
        fake_repo = self.base / "repo"
        (fake_repo / "src").mkdir(parents=True)
        (fake_repo / "virtual-gpu").mkdir()
        shutil.copy2(repo_path("sandbox-game-lib"), fake_repo / "src/sandbox-game-lib")
        stale = self.write_exec(fake_repo / "sandbox-xwayland-satellite", "#!/bin/sh\nexit 1\n")
        vg = self.write_exec(fake_repo / "virtual-gpu/xwayland-no-glamor", "#!/bin/sh\nexit 0\n")
        home = self.base / "home"
        installed = self.write_exec(home / ".local/lib/sandbox-game/sandbox-xwayland-satellite",
                                    "#!/bin/sh\nexit 0\n")
        result = subprocess.run(
            ["bash", "-c",
             '. "$1"; printf "%s\\n%s\\n" "$(sandbox_helper sandbox-xwayland-satellite)" '
             '"$(sandbox_helper virtual-gpu/xwayland-no-glamor)"',
             "lib", str(fake_repo / "src/sandbox-game-lib")],
            env={**os.environ, "HOME": str(home), "PATH": SAFE_PATH},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(lines, [str(installed), str(vg)])
        self.assertNotEqual(lines[0], str(stale))

    def test_missing_nwjs_plugin_does_not_pick_up_cwd_file(self):
        home, game = self.game_home()
        (game / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
        nwjs = self.base / "nwjs"
        nwjs.mkdir()
        self.write_exec(nwjs / "nw", "#!/bin/sh\nexit 0\n")
        prefs_dir = home / ".config/sandbox-game/games"
        prefs_dir.mkdir(parents=True)
        (prefs_dir / "derived").write_text("save_slots=1\n", encoding="utf-8")
        decoy_dir = self.base / "cwd"
        decoy_dir.mkdir()
        (decoy_dir / "nwjs-save-slots.js").write_text("// decoy\n", encoding="utf-8")
        backend, record = self.backend()
        result = subprocess.run(
            [str(repo_path("Sandbox game"))],
            cwd=decoy_dir,
            env=self.script_env(home, SANDBOX_BACKEND=backend, NWJS_DIR=nwjs,
                                SANDBOX_DIALOG=self.dialog(0),
                                NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=str(game) + "\n"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nwjs-save-slots.js is not installed beside sandbox-game-lib", result.stderr)
        lines = record.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines, [f"--print-name {game}"],
                         "backend launched instead of aborting on missing plugin")

    def test_uid_helper_is_resolved_when_the_lib_is_sourced_by_file_name(self):
        # ${BASH_SOURCE%/*} on a slashless name is the file itself; the helper
        # is beside the real file, not inside a folder named after it.
        libdir = self.base / "lib"
        libdir.mkdir()
        shutil.copy(repo_path("sandbox-game-lib"), libdir / "sandbox-game-lib")
        helper = self.write_exec(libdir / "sandbox-uid", "#!/bin/sh\nexit 0\n")
        result = subprocess.run(
            ["bash", "-c", 'source sandbox-game-lib; printf "%s\\n" "$SANDBOX_UID_HELPER"'],
            cwd=libdir, env={**os.environ, "PATH": SAFE_PATH},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), str(helper))

    def test_a_lock_that_cannot_be_taken_is_reported(self):
        # A failed redirection on the bare exec special builtin ends a
        # POSIX-mode shell outright; command exec leaves it to the caller,
        # which says why instead.
        home = self.base / "home"
        locks = home / ".config" / "sandbox-game" / ".locks"
        (locks / "game-game").mkdir(parents=True)   # a lock target that is a folder
        result = subprocess.run(
            ["bash", "--posix", "-c",
             '. "$1"; NAME=game; prefs_save \'{"scope":"game"}\'; echo SURVIVED',
             "prefs", str(repo_path("sandbox-game-lib"))],
            env={**os.environ, "HOME": str(home),
                 "XDG_CONFIG_HOME": str(home / ".config")},
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Cannot lock game", result.stderr)


    def test_discord_settings_save_and_return_to_default(self):
        # The preferences window sends "inherit": "discord" for Default; the
        # key then leaves the game's file. A malformed choice or ID saves
        # nothing.
        home = self.base / "home"
        games = home / ".config" / "sandbox-game" / "games"
        games.mkdir(parents=True)

        def save(response):
            return subprocess.run(
                ["bash", "-c", '. "$1"; NAME=game; prefs_save "$2"',
                 "prefs", str(repo_path("sandbox-game-lib")), json.dumps(response)],
                env={**os.environ, "HOME": str(home),
                     "XDG_CONFIG_HOME": str(home / ".config")},
                capture_output=True, text=True, timeout=30)

        result = save({"scope": "game", "discord": "full",
                       "discord_app_id": "1493468373311422615"})
        self.assertEqual(result.returncode, 0, result.stderr)
        text = (games / "game").read_text()
        self.assertIn("discord=full\n", text)
        self.assertIn("discord_app_id=1493468373311422615\n", text)

        result = save({"scope": "game", "discord_app_id": "", "inherit": "discord"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("discord=", (games / "game").read_text())

        for bad in ({"scope": "game", "discord": "sometimes"},
                    {"scope": "game", "discord": "detect", "discord_app_id": "123"}):
            before = (games / "game").read_text()
            result = save(bad)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("no settings were saved", result.stderr)
            self.assertEqual((games / "game").read_text(), before)

class LayerRelocationTests(ScriptTestCase):
    def test_relocate_layers_moves_a_layer_the_game_left_closed(self):
        # A game can leave its rw/ at mode 000; moving a folder writes its
        # "..", so the relocation opens what it moves.
        cap = self.base / "cap"
        (cap / "rw").mkdir(parents=True)
        (cap / "work").mkdir()
        (cap / "rw" / "save.txt").write_text("", encoding="utf-8")
        harness = (shell_function("unlock_dirs", "sandbox-game")
                   + shell_function("relocate_layers", "sandbox-game")
                   + textwrap.dedent(f"""
                     chmod 000 {shlex.quote(str(cap / 'rw'))}
                     relocate_layers {shlex.quote(str(cap))} || exit 1
                     [ -d {shlex.quote(str(cap / 'overlay' / 'rw'))} ] || {{ echo no-rw; exit 1; }}
                     [ -f {shlex.quote(str(cap / 'overlay' / 'rw' / 'save.txt'))} ] || {{ echo no-file; exit 1; }}
                     [ -e {shlex.quote(str(cap / 'work'))} ] && {{ echo work-left; exit 1; }}
                     echo moved
                     """))
        result = subprocess.run(["bash", "-c", harness], capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "moved\n")


class FailedLaunchLogTests(ScriptTestCase):
    """Where "Sandbox game" leaves the log of a launch that never began."""

    def failing_launch(self, home, game, backend, dialog):
        return subprocess.run(
            [str(repo_path("Sandbox game"))],
            env=self.script_env(home, SANDBOX_BACKEND=str(backend),
                                SANDBOX_DIALOG=str(dialog),
                                NAUTILUS_SCRIPT_SELECTED_FILE_PATHS=str(game) + "\n"),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    def failing_backend(self, rc):
        # Fails before writing the pre-launch boundary: as a second launch of
        # a running game would.
        return self.write_exec(self.base / f"backend-{rc}", f"""#!/bin/bash
case "$1" in
    --print-name) printf 'derived\\n'; exit 0 ;;
esac
printf 'the game is already running\\n' >&2
exit {rc}
""")

    def test_a_failure_before_the_boundary_keeps_lastrun_and_gets_its_own_log(self):
        home, game = self.game_home()
        (game / "Start.sh").write_text("", encoding="utf-8")
        backend = self.failing_backend(23)
        shown = self.base / "shown"
        dialog = self.write_exec(self.base / "dialog",
                                 f"#!/bin/bash\ncat > {shlex.quote(str(shown))}\nexit 0\n")
        cap = home / "game-sandboxes" / "derived"
        cap.mkdir(parents=True)
        (cap / "lastrun.log").write_text("a previous run's log\n", encoding="utf-8")

        result = self.failing_launch(home, game, backend, dialog)
        self.assertEqual(result.returncode, 23, result.stderr)
        # lastrun.log may belong to a game still running: not overwritten.
        self.assertEqual((cap / "lastrun.log").read_text(encoding="utf-8"),
                         "a previous run's log\n")
        # The failure has a log of its own, past the EXIT trap's reach.
        failed = cap / "launch-failed.log"
        self.assertIn("the game is already running", failed.read_text(encoding="utf-8"))
        # And the dialog names that one, not the launch folder it just deleted.
        self.assertIn(f"log: {failed}", shown.read_text(encoding="utf-8"))
        self.assertEqual(list(cap.glob(".launch.*")), [])

    def test_a_failure_with_no_lastrun_log_takes_the_name_itself(self):
        home, game = self.game_home()
        (game / "Start.sh").write_text("", encoding="utf-8")
        backend = self.failing_backend(1)
        shown = self.base / "shown"
        dialog = self.write_exec(self.base / "dialog",
                                 f"#!/bin/bash\ncat > {shlex.quote(str(shown))}\nexit 0\n")
        cap = home / "game-sandboxes" / "derived"

        result = self.failing_launch(home, game, backend, dialog)
        self.assertEqual(result.returncode, 1, result.stderr)
        log = cap / "lastrun.log"
        self.assertIn("the game is already running", log.read_text(encoding="utf-8"))
        self.assertIn(f"log: {log}", shown.read_text(encoding="utf-8"))
        self.assertFalse((cap / "launch-failed.log").exists())


class InstallAdminModeTests(ScriptTestCase):
    """The administrator modes of install.sh touch neither source nor sound."""

    def stub(self, name, body):
        return self.write_exec(self.base / "bin" / name, body)

    def sound_server_present(self, home):
        # A previous --restrict-audio: what used to make every mode check
        # the running PipeWire's version.
        service = home / ".config" / "systemd" / "user" / "sandbox-pulse.service"
        service.parent.mkdir(parents=True)
        service.write_text("", encoding="utf-8")
        return service

    def pipewire_probe(self):
        log = self.base / "pw-cli.log"
        self.stub("pw-cli", f'printf "%s\\n" "$@" > {shlex.quote(str(log))}\nexit 0\n')
        return log

    def admin_env(self, home):
        return {**os.environ, "HOME": str(home),
                "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "PATH": str(self.base / "bin") + os.pathsep + SAFE_PATH}

    def test_piped_uninstall_selinux_needs_no_source_and_asks_no_sound_server(self):
        # Removing the module from a pipe: nothing is beside the script, so
        # there is no source to read, and the mode has no business with the
        # user's sound setup either.
        home = self.base / "home"
        home.mkdir()
        self.sound_server_present(home)
        self.stub("id", 'printf "0\\n"')          # the administrator's identity
        self.stub("semodule", "exit 0")           # -l names nothing: not loaded
        pw_log = self.pipewire_probe()
        curl_log = self.base / "curl.log"
        self.stub("curl", f'printf "%s\\n" "$@" > {shlex.quote(str(curl_log))}; exit 1\n')
        result = subprocess.run(["bash", "-s", "--", "--uninstall-selinux"],
                                input=read("install.sh"), text=True,
                                env=self.admin_env(home), cwd=self.base,
                                capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("is not loaded", result.stdout)
        self.assertFalse(curl_log.exists(), "the removal downloaded a source tree")
        self.assertFalse(pw_log.exists(),
                         "the removal asked the sound server for its version")

    def test_gvisor_is_built_only_when_asked_for(self):
        checkout, home = self.base / "checkout", self.base / "home"
        home.mkdir()
        shutil.copytree(ROOT, checkout, ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "handoff", "runtime"))
        build = checkout / "virtual-gpu/gvisor/build-runsc.sh"
        build.write_text('#!/bin/sh\n[ ! -e "$(dirname "$0")/broken" ] || exit 1\n'
                         'mkdir -m 700 "$1" && echo one > "$1/runsc"\n')
        env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
               "XDG_DATA_HOME": str(home / ".local/share"), "XDG_RUNTIME_DIR": str(self.base)}

        def install(*options, code=0):
            result = subprocess.run([str(checkout / "install.sh"), *options], env=env, text=True,
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, code, result.stderr)
            return result.stdout + result.stderr
        folder = home / ".local/lib/sandbox-game/virtual-gpu/gvisor"
        runtime = folder / "runtime"
        self.assertNotIn("gVisor", install())
        self.assertTrue((folder / "sandbox-gvisor").is_file())
        preload = {"xwayland-fresh-buffers.so"} if shutil.which("cc") else set()
        self.assertEqual({path.name for path in folder.iterdir()}, {"sandbox-gvisor", "pulse.py"} | preload)
        install("--gvisor")
        self.assertEqual((runtime / "runsc").read_text(), "one\n")
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o755)
        self.assertNotIn("gVisor", install())
        # A failed build leaves the one there is, and nothing else.
        (build.parent / "broken").touch()
        self.assertIn("could not build gVisor", install("--gvisor", code=1))
        self.assertEqual((runtime / "runsc").read_text(), "one\n")
        self.assertEqual({path.name for path in folder.iterdir()}, {"runtime", "sandbox-gvisor", "pulse.py"} | preload)
        # Patched differently since, the one there is keeps working.
        with (build.parent / "venus-dmabuf.patch").open("a") as patch:
            patch.write("changed\n")
        self.assertIn("--gvisor rebuilds it", install())
        self.assertTrue(runtime.exists())
        install("--uninstall")
        self.assertFalse(folder.exists())

    def test_selinux_mode_leaves_the_sound_server_alone(self):
        # From a checkout, so the source is there to be read: the policy mode
        # still has nothing to do with the user's sound setup.
        checkout = self.base / "checkout"
        checkout.mkdir()
        shutil.copy2(ROOT / "install.sh", checkout / "install.sh")
        (checkout / "src").mkdir()
        shutil.copy2(repo_path("sandbox-game"), checkout / "src/sandbox-game")
        shutil.copy2(repo_path("sandbox-game-lib"), checkout / "src/sandbox-game-lib")
        home = self.base / "home"
        home.mkdir()
        self.sound_server_present(home)
        self.stub("id", 'printf "0\\n"')
        self.stub("semodule", "exit 0")
        pw_log = self.pipewire_probe()
        result = subprocess.run(["bash", str(checkout / "install.sh"), "--selinux"],
                                text=True, env=self.admin_env(home), cwd=self.base,
                                capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(pw_log.exists(),
                         "the policy mode asked the sound server for its version")


if __name__ == "__main__":
    unittest.main()
