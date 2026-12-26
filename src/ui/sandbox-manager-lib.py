"""Library, preferences and process operations for the desktop manager.

No GTK imports here: every game and installer still runs through sandbox-game.
Metadata lives outside the writable mounts handed to games.
"""
import concurrent.futures
import fcntl
import json
import hashlib
import os
import re
import resource
import selectors
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path


NAME = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")
# Where removable drives are mounted. See Library.folder_state.
REMOVABLE_ROOTS = (Path("/run/media"), Path("/media"), Path("/mnt"))
# Bound what an icon extractor can make the host buffer or decode.
MAX_ICON_PNG_BYTES = 1024 * 1024
MAX_ICON_STDERR_BYTES = 64 * 1024
MAX_ICON_DIM = 512
ICON_TIMEOUT = 5
ICON_TMPFS_BYTES = 64 * 1024 * 1024


@contextmanager
def timed(step):
    if os.environ.get("SANDBOX_MANAGER_TIMING") != "1":
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        print(f"sandbox-manager: {step} {(time.perf_counter() - start) * 1000:.1f} ms",
              file=sys.stderr)


def safe_resolve(path, strict=False):
    """PATH resolved, or None when the filesystem cannot answer (a loop, EACCES)."""
    try:
        # Since Python 3.13 non-strict resolve() also tolerates symlink
        # loops. Only missing paths (e.g. unmounted drives) are wanted.
        if not strict and hasattr(os.path, "ALLOW_MISSING"):
            return Path(os.path.realpath(path, strict=os.path.ALLOW_MISSING))
        return Path(path).resolve(strict=strict)
    except (OSError, RuntimeError):
        return None


def valid_name(name):
    # A leading hyphen would look like an option to anything handed the
    # name, exactly as sandbox-game-lib's valid_name refuses it; .locks
    # holds sandbox-game's locks, and .trackerignore is a file of its own.
    return bool(NAME.fullmatch(name)) and name not in (".", "..", ".locks", ".trackerignore")


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_write(path, text, mode=None, parents=True):
    """Replace PATH with TEXT, a str or bytes, never leaving a partial file.

    PARENTS=False writes only inside a folder that already exists, so a folder
    removed meanwhile, such as a deleted sandbox's capture, is not made again."""
    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    binary = isinstance(text, bytes)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="wb" if binary else "w", encoding=None if binary else "utf-8",
                                         dir=path.parent, prefix=".manager-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def mount_point(path):
    """The mount point holding PATH, or its nearest existing parent."""
    path = Path(os.path.abspath(path))
    while not os.path.ismount(path):
        path = path.parent
    return path


def fstab_mount_points(fstab=Path("/etc/fstab")):
    try:
        lines = fstab.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    points = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 2 and not fields[0].startswith("#") and fields[1].startswith("/"):
            # Blanks in paths are written as octal escapes: \040 for a space.
            points.append(Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), fields[1])))
    return points


def read_settings(path):
    values = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            key, separator, value = line.partition("=")
            if separator and not key.lstrip().startswith("#"):
                values[key.strip()] = value.strip()
    except FileNotFoundError:
        pass
    return values


def desktop_string(text):
    """TEXT as a desktop entry string value."""
    text = text.replace("\\", "\\\\").replace("\n", "\\n").replace("\t", "\\t").replace("\r", "\\r")
    return "\\s" + text[1:] if text.startswith(" ") else text


def window_class(entry):
    """An optional exact match for a window's own class or Wayland app ID."""
    value = entry.get("window_class", "")
    if not isinstance(value, str) or "\0" in value or (value and value.splitlines() != [value]):
        raise ValueError("The window class must be a single line")
    return value.strip()


# Characters the desktop entry spec says an Exec argument must be quoted for.
EXEC_RESERVED = re.compile(r"""[\s"'\\><~|&;$*?#()`]""")


def desktop_exec_argument(text):
    """TEXT as one argument of a desktop entry's Exec key: quoted only when it
    must be, as menu editors take a quoted program for a missing one."""
    text = text.replace("%", "%%")
    if text and not EXEC_RESERVED.search(text):
        return text
    for char in ('\\', '"', '`', '$'):
        text = text.replace(char, '\\' + char)
    # The string parser undoes one level of backslashes before Exec is split,
    # so escape the quoted argument as a string value: that also turns raw
    # newlines, tabs and carriage returns into the only forms Exec can hold.
    return desktop_string('"' + text + '"')


def prefix_removal_report(output, capture):
    """What sandbox-game --remove-prefix said it moved and kept: (lines to
    show, the folder it kept files in or None)."""
    lines, kept = [], None
    for line in output.splitlines():
        if not line.strip() or line.startswith("removed the Windows prefix"):
            continue
        match = re.fullmatch(r"kept .* in (/.+):", line)
        if match:
            # shown() may have changed the path, so trust only the folder name.
            name = match.group(1).rsplit("/", 1)[-1]
            if re.fullmatch(r"prefix-userdata(-[0-9]+)?", name):
                kept = Path(capture) / name
        lines.append(line if line.startswith(" ") else line[:1].upper() + line[1:])
    return lines, kept


class Library:
    SHORTCUTS = ("menu", "desktop")

    def __init__(self, backend, helpers, launcher, home=None, config=None, data=None, desktop=None):
        self.backend = Path(backend)
        self.helpers = Path(helpers)
        self.launcher = Path(launcher)
        self.home = Path(home) if home is not None else Path.home()
        self.root = self.home / "game-sandboxes"
        self.config = Path(config) if config is not None else Path(
            os.environ.get("XDG_CONFIG_HOME") or self.home / ".config") / "sandbox-game"
        self.data = Path(data) if data is not None else Path(
            os.environ.get("XDG_DATA_HOME") or self.home / ".local/share")
        cache = self.home / ".cache"
        if home is None and os.environ.get("XDG_CACHE_HOME"):
            cache = Path(os.environ["XDG_CACHE_HOME"])
        self.folder_index = cache / "sandbox-game/folder-index.json"
        self.desktop = Path(desktop) if desktop is not None else None
        # Held briefly around each write, so each one is over what the last saved.
        self.lock = threading.RLock()
        # One folder search at a time. It walks the folders without the lock
        # above: a game started meanwhile must not wait for the walk.
        self.search_lock = threading.Lock()
        # The icon reader's filter is built once, without the lock above either.
        self.icon_filter_lock = threading.Lock()
        self._icon_filter = None
        # Running sandbox-get-runtime children, so that quitting can end them.
        self.download_processes, self.downloads_stopped = set(), False
        self.download_lock = threading.Lock()

    def helper(self, name):
        """Resolve a private helper from self.helpers: flat (installed or test
        dir) first, then the checkout subdirectories under src/."""
        for candidate in (
            self.helpers / name,
            self.helpers / "src" / name,
            self.helpers / "src/ui" / name,
            self.helpers / "src/engines" / name,
            self.helpers / "src/engines/nwjs" / name,
            self.helpers / "src/security" / name,
            self.helpers / "ui" / name,
            self.helpers / "engines" / name,
            self.helpers / "engines/nwjs" / name,
            self.helpers / "security" / name,
        ):
            if candidate.exists():
                return candidate
        return self.helpers / name

    def capture(self, name):
        if not valid_name(name):
            raise ValueError("Invalid sandbox name")
        path = self.root / name
        if path.is_symlink():
            raise ValueError("Sandbox folders must not be symbolic links")
        return path

    def upper_layer(self, name):
        """The game overlay's upper folder, or the old one in a capture not moved yet."""
        capture = self.capture(name)
        upper = capture / "overlay" / "rw"
        return upper if upper.exists() else capture / "rw"

    def entries(self, rescan=False):
        if not self.root.exists():
            return []
        entries = [self.load_entry(capture) for capture in self.root.iterdir()
                   if capture.is_dir() and not capture.is_symlink() and valid_name(capture.name)]
        if rescan:
            try:
                self.folder_index.unlink(missing_ok=True)
            except OSError:
                pass
            # Drop even descriptions only used later by Settings or the
            # background search. The first lookup repopulates each one.
            for entry in entries:
                try:
                    (self.capture(entry["name"]) / "detect.json").unlink(missing_ok=True)
                except (OSError, ValueError):
                    pass
        return sorted(entries, key=lambda entry: entry["title"].casefold())

    def entry(self, name):
        """One entry as entries() shows it, read afresh."""
        return self.load_entry(self.capture(name))

    def load_entry(self, capture, display=True):
        entry = read_json(capture / "manager.json")
        source = read_json(capture / "source.json")
        # Defaults also make captures created before the manager visible.
        entry.update(name=capture.name, title=str(entry.get("title", capture.name)))
        entry.setdefault("kind", "existing")
        entry.setdefault("selection", source.get("directory", ""))
        entry.setdefault("directory", source.get("directory", ""))
        entry.setdefault("program", "")
        entry.setdefault("arguments", "")
        if "window_class" in entry:
            try:
                entry["window_class"] = window_class(entry)
            except ValueError:
                del entry["window_class"]
        if display:
            entry["title"] = self.display_title(entry)
        return entry

    def update_entry(self, name, derive_title=False, **changes):
        """Change only these fields of the entry as saved now, keeping whatever
        else changed since it was shown: a game reconnected meanwhile, say."""
        with self.lock:
            entry = {**self.load_entry(self.capture(name), display=False), **changes}
            if derive_title:
                entry["title"] = self.display_title(entry)
            self.save_entry(entry)
            return self.entry(name)

    @staticmethod
    def display_title(entry):
        title = entry.get("title", entry["name"])
        if entry.get("kind") == "existing" and title == entry["name"] \
                and not entry.get("title_custom") and entry.get("directory"):
            return Path(entry["directory"]).name or title
        return title

    def save_entry(self, entry):
        if entry.get("kind") not in ("windows", "existing"):
            raise ValueError("Unknown sandbox type")
        for key in ("name", "title", "directory", "selection", "program", "arguments", "volume"):
            if not isinstance(entry.get(key, ""), str) or "\0" in entry.get(key, ""):
                raise ValueError(f"Invalid {key}")
        if not entry["title"].strip():
            raise ValueError("Give the sandbox a name")
        window_class(entry)
        shlex.split(entry.get("arguments", ""))
        capture = self.capture(entry["name"])
        with self.lock:
            if not capture.is_dir():
                raise ValueError("This sandbox no longer exists")
            atomic_write(capture / "manager.json",
                         json.dumps(entry, ensure_ascii=False, indent=2) + "\n", parents=False)

    def installation(self, entry):
        """Describe where the installed game lives, independently of its runner."""
        directory = entry.get("directory", "")
        if directory:
            folder = safe_resolve(directory)
            capture = safe_resolve(self.capture(entry["name"]))
            if folder is not None and capture is not None and folder.is_relative_to(capture):
                return "sandbox"
            return "external"
        if entry.get("kind") == "windows":
            return "sandbox"
        return "unknown"

    def matches(self, entry, query="", location="all", installation=None, runtime=""):
        """INSTALLATION, when known, saves looking at the game's folder again.
        The query also finds games by what runs them (RUNTIME), so "VX Ace" or
        "mkxp" lists those."""
        query = query.casefold()
        # "renpy" finds Ren'Py games too.
        bare = query.replace("'", "")
        return (query in entry["title"].casefold()
                or (bare and bare in runtime.casefold().replace("'", ""))
                or query in runtime.casefold()) and (
            location == "all" or (installation or self.installation(entry)) == location)

    def game_folders(self):
        folders = read_json(self.config / "game-folders.json").get("folders", [])
        if not isinstance(folders, list):
            return []
        return [Path(folder) for folder in folders
                if isinstance(folder, str) and "\0" not in folder and Path(folder).is_absolute()]

    @staticmethod
    def game_folder_path(text):
        """A search location as typed, checked without touching the disk:
        unmounted drives are valid settings too."""
        text = str(text).strip()
        if not text or "\0" in text:
            raise ValueError("Enter a folder path")
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise ValueError("Game folder locations must be absolute paths")
        return path

    def save_game_folders(self, folders):
        paths = []
        for folder in folders:
            # Never create these folders.
            resolved = safe_resolve(self.game_folder_path(folder))
            if resolved is None:
                continue  # a broken path cannot be searched
            path = str(resolved)
            if path not in paths:
                paths.append(path)
        atomic_write(self.config / "game-folders.json", json.dumps({"folders": paths}, indent=2) + "\n")

    def folder_state(self, entry):
        """present; missing, to be searched for; or unavailable: on a drive
        that is not mounted, which keeps its saved location until it is back."""
        selection = entry.get("selection", "")
        if not selection:
            return "missing"
        path = Path(selection)
        try:
            if path.exists():
                return "present"
            volume = entry.get("volume")
            if volume:
                return "missing" if os.path.ismount(volume) else "unavailable"
            # Located before the volume was recorded: a mount point on the way
            # that is not mounted, from fstab or for a removable drive.
            for point in fstab_mount_points():
                if point != Path("/") and path.is_relative_to(point) and not os.path.ismount(point):
                    return "unavailable"
            existing = path.parent
            while not existing.exists():
                existing = existing.parent
            if any(path.is_relative_to(root) and not mount_point(existing).is_relative_to(root)
                   for root in REMOVABLE_ROOTS):
                return "unavailable"
        except OSError:
            return "unavailable"
        return "missing"

    def sandbox_names(self, folders):
        """sandbox-game's own names for FOLDERS: derive_name, NAME_MAP and all."""
        if not folders:
            return []
        result = subprocess.run(["bash", "-c", '. "$1" && derive_names', "names",
                                 str(self.helper("sandbox-game-lib"))],
                                input=b"".join(os.fsencode(f) + b"\0" for f in folders),
                                capture_output=True, check=True, timeout=60)
        names = [os.fsdecode(name) for name in result.stdout.split(b"\0")[:-1]]
        if len(names) != len(folders):
            raise ValueError("Cannot name game folders")
        return names

    def walk_game_folders(self, previous, listings):
        """Check each directory down to depth three, only listing children
        where the parent changed. A nested move need not touch the root."""
        visited = {}
        captures = safe_resolve(self.root)
        if captures is None:
            return []
        pending = [(folder, 0) for folder in self.game_folders()]
        while pending:
            folder, depth = pending.pop()
            # Each child adds one non-symlink component to a checked
            # parent. Only configured roots can start inside a capture.
            if folder == captures:
                continue
            if depth == 3:
                # Leaves need no listing. Only stat them when they match.
                visited.setdefault(folder, depth)
                continue
            try:
                info = folder.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    continue  # never descend through a symlink, even on a cache hit
                if depth == 0:
                    folder = safe_resolve(folder, strict=True)
                    if folder is None or folder.is_relative_to(captures):
                        continue
                if visited.get(folder, 4) <= depth:
                    continue
                visited[folder] = depth
                stamp = [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
                cached = previous.get(str(folder))
                if (isinstance(cached, list) and len(cached) == 2 and cached[0] == stamp
                        and isinstance(cached[1], list)
                        and all(isinstance(name, str) and name and not name.startswith(".")
                                and "/" not in name and "\0" not in name for name in cached[1])):
                    names = cached[1]
                else:
                    with os.scandir(folder) as children:
                        names = [child.name for child in children if not child.name.startswith(".")
                                 and child.is_dir(follow_symlinks=False)]
                listings[str(folder)] = [stamp, names]
                pending.extend((folder / name, depth + 1) for name in names)
            except (OSError, RuntimeError):
                continue  # unavailable drives must not hide the rest of the library
        return list(visited)

    def indexed_folders(self, recorded):
        """Reuse derive_name results across launches and repeated basenames.
        The index contains candidates only. Check actual games on every search."""
        cache = read_json(self.folder_index)
        previous = cache.get("listings")
        listings = {}
        folders = self.walk_game_folders(previous if isinstance(previous, dict) else {}, listings)
        if not folders:
            return [], {}
        # The map in sandbox-game-lib and Bash's locale affect derive_name.
        locale = [os.environ.get(var) for var in ("LANG", "LC_ALL", "LC_CTYPE", "LC_COLLATE")]
        rules = self.fingerprint([self.helper("sandbox-game-lib")], json.dumps(locale).encode()).hex()
        known = cache.get("names") if cache.get("rules") == rules else None
        if not isinstance(known, dict):
            known = {}
        bases = {folder.name for folder in folders}
        bases.update(Path(path).name for path in recorded)
        names = {base: known[base] for base in bases
                 if isinstance(known.get(base), str) and valid_name(known[base])}
        missing = sorted(bases - names.keys())
        if missing:
            names.update(zip(missing, self.sandbox_names(missing)))
        current = dict(rules=rules, listings=listings, names=names)
        if current != cache:
            try:
                atomic_write(self.folder_index, json.dumps(current))
            except OSError:
                pass  # a read-only cache must not stop reconnection
        return folders, names

    def find_game_folders(self, entries):
        """Match known games under configured roots; never execute game launchers."""
        return {name: sorted(matches) for name, matches in self.search_game_folders(entries).items()}

    def search_game_folders(self, entries):
        """{name: {selection: game folder}} for each of ENTRIES."""
        found = {entry["name"]: {} for entry in entries}
        wanted = [entry for entry in entries
                  if entry.get("kind") == "existing" and self.installation(entry) != "sandbox"]
        if not wanted:
            return found
        # A renamed display title must not change which files a sandbox uses.
        recorded = [entry["directory"] for entry in wanted if entry.get("directory")]
        folders, names = self.indexed_folders(recorded)
        if not folders:
            return found
        keys = {}
        for entry in wanted:
            key = names[Path(entry["directory"]).name] if entry.get("directory") else entry["name"]
            keys.setdefault(key, []).append(entry)
        for resolved in folders:
            matches = keys.get(names[resolved.name])
            if not matches or safe_resolve(resolved, strict=True) != resolved or not resolved.is_dir():
                continue
            for entry in matches:
                selection = resolved
                if entry.get("directory") and entry.get("selection"):
                    try:
                        selection = resolved / Path(entry["selection"]).relative_to(entry["directory"])
                    except ValueError:
                        continue
                try:
                    if not selection.exists() or not selection.resolve().is_relative_to(resolved):
                        continue
                    info = self.describe(selection, entry["name"])
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    continue
                if info.get("engine"):
                    info_folder = safe_resolve(info["directory"])
                    if info_folder is not None and info_folder == resolved:
                        found[entry["name"]][str(selection)] = str(resolved)
        return found

    def reconnect(self, entry, selection):
        with self.lock:
            selection = safe_resolve(selection, strict=True)
            if selection is None:
                raise ValueError("The selected game folder is not available")
            info = self.describe(selection, entry["name"])
            if not info.get("engine"):
                raise ValueError("No supported game was found. Select its launcher or game folder.")
            # Over the entry as saved now: a background search must keep any
            # details edited since it started.
            return self.update_entry(entry["name"], derive_title=True, selection=str(selection),
                                     directory=info["directory"], engine=info["engine"],
                                     volume=str(mount_point(info["directory"])))

    def refresh(self):
        """entries(), once missing games found in the game folders are reconnected."""
        with self.search_lock:
            with timed("refresh entries"):
                entries = self.entries()
            with timed("refresh Proton detection"):
                entries = self.redetect_proton(entries)
            with timed("refresh folder states"):
                states = {entry["name"]: self.folder_state(entry) for entry in entries
                          if entry.get("kind") == "existing"}
            with timed("refresh folder search"):
                found = self.search_game_folders([entry for entry in entries
                                                  if states.get(entry["name"]) == "missing"])
            with timed("refresh reconnect"), self.lock:
                return self.apply_search(entries, states, found)

    def redetect_proton(self, entries):
        """ENTRIES, with those saved as Proton that may run natively now
        detected again: a game that runs natively now (an EVB-packed RPG Maker
        one, or one updated with a Linux build) would otherwise stay labelled
        Proton, and never offer Remove Windows prefix. Games with a prefix are
        always looked at, since nothing else shows the difference; others only
        when an EVB-packed .exe makes that likely."""
        candidates = []
        for entry in entries:
            try:
                if entry.get("engine") == "proton" and entry.get("kind") != "windows" \
                        and ((self.capture(entry["name"]) / "compat" / "pfx").is_dir()
                             or self.proton_may_run_natively(entry)):
                    candidates.append(entry)
            except (OSError, ValueError):
                continue
        engines = self.detect_engines(candidates)
        result = []
        for entry in entries:
            engine = engines.get(entry["name"])
            if engine and engine != "proton":
                try:
                    entry = self.update_entry(entry["name"], engine=engine)
                except (OSError, RuntimeError, ValueError):
                    pass
            result.append(entry)
        return result

    def detect_engines(self, entries):
        """Only available games with successful detections, keyed by name."""
        pairs = []
        for entry in entries:
            selection = entry.get("selection")
            try:
                if selection and Path(selection).exists():
                    pairs.append((selection, entry["name"]))
            except (OSError, ValueError):
                continue
        try:
            if len(pairs) == 1:
                answers = [self.describe(*pairs[0])]
            else:
                answers = self.descriptions(pairs)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return {}
        return {name: info["engine"] for (_, name), info in zip(pairs, answers) if info}

    @staticmethod
    def proton_may_run_natively(entry):
        """Cheaply whether a game saved as Proton may run on NW.js now: an .exe
        packed by Enigma Virtual Box at the top of its folder, or the Windows
        NW.js runtime there, whose app may be a zip. Games without one, which
        a Linux build or a new runtime does not change, are not described."""
        directory = entry.get("directory")
        if not directory:
            return False
        folder = Path(directory)
        try:
            with os.scandir(folder) as entries:
                for item in entries:
                    # A package.nw folder runs on NW.js as it is.
                    if item.name.casefold() == "package.nw" \
                            and item.is_dir(follow_symlinks=False):
                        return True
                    if not item.is_file(follow_symlinks=False):
                        continue
                    if item.name.casefold() in ("package.nw", "nw.pak", "nw.dll"):
                        return True
                    if not item.name.casefold().endswith(".exe"):
                        continue
                    if b".enigma1" in Library.read_regular(folder / item.name, 0, 4096):
                        return True
        except OSError:
            return False
        return False

    def apply_search(self, entries, states, found):
        """refresh()'s reconnections, under the lock, over what was saved during the walk."""
        # A folder several sandboxes match, or another one uses, is left to
        # Locate game: two sandboxes would otherwise share one game folder.
        # Uses are read again: one may have been located by hand during the walk.
        claims = {}
        for matches in found.values():
            for folder in set(matches.values()):
                claims[folder] = claims.get(folder, 0) + 1
        for entry in self.entries():
            if entry.get("directory") and (entry.get("kind") != "existing"
                                           or self.folder_state(entry) != "missing"):
                resolved = safe_resolve(entry["directory"])
                if resolved is not None:
                    claims[str(resolved)] = 2
        for index, entry in enumerate(entries):
            matches = found.get(entry["name"], {})
            if len(matches) != 1:
                continue
            (selection, folder), = matches.items()
            if claims[folder] > 1:
                continue
            try:
                latest = self.entry(entry["name"])
                if any(latest.get(key) != entry.get(key) for key in ("kind", "directory", "selection")):
                    entries[index] = latest  # located by hand meanwhile
                    continue
                entries[index] = self.reconnect(entry, selection)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass  # a drive may disappear during scanning
        # Which drive each game is on, to tell it missing from unplugged later.
        for index, entry in enumerate(entries):
            if states.get(entry["name"]) == "present" and entry.get("directory") and not entry.get("volume"):
                try:
                    # Read again: it may have been relocated during the walk, and
                    # the drive it is on now is not the one the snapshot saw.
                    latest = self.entry(entry["name"])
                    if latest.get("directory") == entry.get("directory") and not latest.get("volume"):
                        latest = self.update_entry(entry["name"],
                                                   volume=str(mount_point(entry["directory"])))
                    entries[index] = latest
                except (OSError, ValueError):
                    pass
        return sorted(entries, key=lambda entry: entry["title"].casefold())

    def icon_sources(self, entry):
        """Only the selected executable and nearby files; never search the host."""
        return self.icon_files(entry)[0]

    def icon_roots(self, entry):
        """The trusted folders icon files may come from, as (folder, parts).

        A game can replace anything it can write to, so a root is a folder it
        cannot replace, followed by parts walked one at a time without
        following links: the external game folder, its own write layer, and
        the Windows drive below the sandbox folder."""
        capture = self.capture(entry["name"])
        try:
            capture = capture.resolve()
        except (OSError, RuntimeError):
            return []
        roots = []
        directory = entry.get("directory", "")
        if directory:
            try:
                folder = Path(directory).resolve()
                if folder.is_dir():
                    roots.append((folder, ()))
            except (OSError, RuntimeError):
                pass
        try:
            upper = self.upper_layer(entry["name"]).resolve()
            if upper.is_dir() and upper.is_relative_to(capture):
                roots.append((upper, ()))
        except (OSError, RuntimeError):
            pass
        try:
            self.windows_drive(entry["name"])
            roots.append((capture, ("compat", "pfx", "drive_c")))
        except ValueError:
            pass
        return roots

    @staticmethod
    def icon_root(path, roots):
        """(folder, parts, relative) for PATH under one of ROOTS, or None.

        ROOTS pairs a trusted folder with the parts below it to walk without
        following links; a plain folder is trusted from itself."""
        path = Path(path)
        if ".." in path.parts:
            return None
        for root in roots:
            anchor, parts = root if isinstance(root, tuple) else (Path(root), ())
            base = Path(anchor).joinpath(*parts)
            try:
                relative = path.relative_to(base)
            except ValueError:
                # A link in a trusted folder's own path, such as a home folder
                # reached through one, is not the game's to swap; the file's
                # own name is still opened without following a link.
                try:
                    relative = path.parent.resolve().relative_to(base.resolve()) / path.name
                except (OSError, RuntimeError, ValueError):
                    continue
            if relative.parts:
                return Path(anchor), tuple(parts), relative
        return None

    def icon_files(self, entry):
        """The candidate files, and the trusted folders they must stay inside."""
        candidates = []
        if entry.get("program"):
            try:
                candidates.append(self.program_host(entry, entry["program"]))
            except ValueError:
                pass
        elif entry.get("selection") and Path(entry["selection"]).is_file():
            # Locale Emulator starts the game beside it: not its own icon.
            if not self.LOCALE_EMULATOR.fullmatch(Path(entry["selection"]).name):
                candidates.append(Path(entry["selection"]))
        directory = entry.get("directory", "")
        folders = []
        for executable in candidates[:]:
            folders.append(executable.parent)
            for suffix in (".ico", ".png"):
                candidates.append(executable.with_suffix(suffix))
        if directory:
            folders.append(Path(directory))
            kirikiri = self.kirikiri_dir(directory)
            if kirikiri is not None:
                folders.append(kirikiri)      # may be one folder down
        for folder in dict.fromkeys(folders):
            for relative in ("icon.png", "icon.ico", "game.png", "game.ico",
                             "window_icon.png", "game/gui/window_icon.png"):
                candidates.append(folder / relative)
            # An imported folder may not have a selected launcher yet.
            try:
                candidates.extend(sorted(path for path in folder.glob("*.exe")
                                         if not self.LOCALE_EMULATOR.fullmatch(path.name))[:12])
                candidates.extend(sorted(folder.glob("*.ico"))[:8])
            except OSError:
                pass
        roots = self.icon_roots(entry)
        safe = []
        for path in dict.fromkeys(candidates):
            try:
                if path.suffix.lower() not in (".exe", ".ico", ".png") or not path.is_file():
                    continue
                # Games can plant symlinks, including icon.png -> a host file.
                found = self.icon_root(path, roots)
                if found is None:
                    continue
                anchor, parts, _ = found
                if not path.resolve().is_relative_to(anchor.joinpath(*parts).resolve()):
                    continue
                safe.append(path)
            except (OSError, RuntimeError):
                continue
        return safe[:32], roots

    @staticmethod
    def open_icon_file(path, roots):
        """Open PATH, without following a link on the way, only if it lies inside ROOTS.

        ROOTS are the trusted folders icon_roots() found, and each file is
        reached from its folder one component at a time, so a game that swaps
        a folder or the file for a link after it was listed cannot change what
        the decoder reads."""
        found = Library.icon_root(path, roots)
        if found is None:
            raise OSError(f"{path} is not a file inside the game")
        anchor, parts, relative = found
        fd = os.open(anchor, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            for part in (*parts, *relative.parts[:-1]):
                next_fd = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                  dir_fd=fd)
                os.close(fd)
                fd = next_fd
            opened = os.open(relative.parts[-1],
                             os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        finally:
            os.close(fd)
        try:
            if not stat.S_ISREG(os.fstat(opened).st_mode):
                raise OSError(f"{path} is not a file inside the game")
            return opened
        except BaseException:
            os.close(opened)
            raise

    NO_ICON = 3  # sandbox-game-icon's status for a file without a usable icon

    def icon_filter(self):
        """The syscall filter for the icon reader, as bwrap --seccomp takes it."""
        with self.icon_filter_lock:
            if not self._icon_filter:
                try:
                    result = subprocess.run([str(self.helper("sandbox-seccomp")), "--nested"],
                                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, timeout=ICON_TIMEOUT)
                except subprocess.TimeoutExpired as error:
                    # Not the timeout of one icon file, after which icon() tries the next.
                    raise OSError("building the icon reader's syscall filter took too long") from error
                if result.returncode or not result.stdout:
                    raise OSError("cannot build the icon reader's syscall filter")
                self._icon_filter = result.stdout
            return self._icon_filter

    @staticmethod
    def no_crash_handler():
        """What goes before a command for the kernel not to start the host's
        crash handler, as root, on what it runs: a core limit of one byte (see
        sandbox-game). It cannot be raised to that from 0."""
        if resource.getrlimit(resource.RLIMIT_CORE)[1] == 0:
            return []
        if shutil.which("prlimit"):
            return ["prlimit", "--core=1:1", "--"]
        # The filter only says that it did so, to the reader's own attempt.
        return [sys.executable, "-I", "-c", "import os, resource, sys; "
                "resource.setrlimit(resource.RLIMIT_CORE, (1, 1)); os.execvp(sys.argv[1], sys.argv[1:])"]

    @staticmethod
    def _run_icon(args, fd, seccomp=None):
        """Run the isolated extractor with both streams bounded and a timeout.
        SECCOMP returns the filter bwrap puts it under."""
        if seccomp is None:
            process = subprocess.Popen(args, stdin=fd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        else:
            with tempfile.TemporaryFile() as program:
                program.write(seccomp())
                program.seek(0)
                number = program.fileno()
                command = [*Library.no_crash_handler(), args[0], "--seccomp", str(number), *args[1:]]
                process = subprocess.Popen(command, stdin=fd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           pass_fds=(number,))
        selector = selectors.DefaultSelector()
        stdout, stderr = bytearray(), bytearray()
        for stream, target, limit in ((process.stdout, stdout, MAX_ICON_PNG_BYTES),
                                      (process.stderr, stderr, MAX_ICON_STDERR_BYTES)):
            selector.register(stream, selectors.EVENT_READ, (target, limit))
        deadline = time.monotonic() + ICON_TIMEOUT
        oversized = False
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, ICON_TIMEOUT)
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    target, limit = key.data
                    target += chunk
                    if len(target) > limit:
                        oversized = True
                        break
                if oversized:
                    break
            if oversized:
                process.kill()
                process.wait()
                return subprocess.CompletedProcess(args, process.returncode, bytes(stdout), bytes(stderr))
            try:
                process.wait(timeout=max(0.001, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            return subprocess.CompletedProcess(args, process.returncode, bytes(stdout), bytes(stderr))
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        finally:
            selector.close()
            for stream in (process.stdout, process.stderr):
                stream.close()

    @staticmethod
    def valid_icon_png(data):
        """Whether DATA is a bounded PNG with valid IHDR and IEND chunks."""
        if not data or len(data) > MAX_ICON_PNG_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return False
        offset, seen_ihdr = 8, False
        while offset < len(data):
            if offset + 12 > len(data):
                return False
            length = struct.unpack_from(">I", data, offset)[0]
            kind = data[offset + 4:offset + 8]
            end = offset + 12 + length
            if length > MAX_ICON_PNG_BYTES or end > len(data):
                return False
            if not seen_ihdr:
                if kind != b"IHDR" or length != 13:
                    return False
                width, height = struct.unpack_from(">II", data, offset + 8)
                if not (0 < width <= MAX_ICON_DIM and 0 < height <= MAX_ICON_DIM):
                    return False
                seen_ihdr = True
            if kind == b"IEND":
                return seen_ihdr and length == 0 and end == len(data)
            offset = end
        return False

    def icon(self, entry):
        sources, roots = self.icon_files(entry)
        fingerprint = []
        helper = self.helper("sandbox-game-icon")
        try:
            info = helper.stat()
            fingerprint.append([str(helper), info.st_size, info.st_mtime_ns])
        except OSError:
            return None
        for path in sources:
            try:
                info = path.stat()
                fingerprint.append([str(path), info.st_size, info.st_mtime_ns])
            except OSError:
                pass
        key = hashlib.sha256(json.dumps(fingerprint).encode()).hexdigest()
        capture = self.capture(entry["name"])
        metadata = read_json(capture / "icon.json")
        cached = capture / "icons" / (key + ".png")
        if cached.is_file():
            return cached
        if metadata.get("key") == key and metadata.get("found") is False:
            return None
        if not helper.is_file():
            return None
        result = None
        # Only an answer from every file is remembered as "no icon": a missing
        # bwrap, a broken GdkPixbuf or a busy system says nothing about them.
        definite = True
        for path in sources:
            try:
                fd = self.open_icon_file(path, roots)
            except OSError:
                continue  # changed since it was listed
            try:
                # The parser/decoder gets one open file, no home, display or network.
                # New GdkPixbuf builds invoke their own Glycin sandbox, so
                # permit that nested decoder while isolating the PE reader too.
                # The syscall filter refuses what neither of them needs. User
                # namespaces, mounts and routing sockets stay open to it, as a
                # bwrap takes those. Landlock cannot help: under it nothing
                # may mount.
                args = ["bwrap", "--unshare-all", "--unshare-user",
                        "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
                        "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                        "--symlink", "usr/lib64", "/lib64", "--dev", "/dev",
                        "--size", str(ICON_TMPFS_BYTES), "--tmpfs", "/tmp",
                        "--proc", "/proc", "--setenv", "HOME", "/tmp",
                        "--ro-bind", str(helper), "/extract.py",
                        "--chdir", "/", "/usr/bin/python3", "-I", "/extract.py", "-"]
                output = self._run_icon(args, fd, seccomp=self.icon_filter)
            except subprocess.TimeoutExpired:
                definite = False
                continue  # this file may just be slow; the others still get a turn
            except OSError:
                definite = False
                break  # no isolation available: keep the generic icon for now
            finally:
                os.close(fd)
            if output.returncode == 0:
                if self.valid_icon_png(output.stdout):
                    result = output.stdout
                    break
                definite = False
                continue  # unexpected helper output is no proof about the file
            # No icon in it, or the helper's CPU limit ended it: that file's answer.
            if output.returncode not in (self.NO_ICON, 128 + signal.SIGXCPU, 128 + signal.SIGKILL):
                definite = False
                continue  # another candidate may still have a usable icon
        if result or definite:
            with self.lock:
                capture = self.capture(entry["name"])
                if not capture.is_dir():
                    return None  # the sandbox was deleted while its icon was read
                if result:
                    cached.parent.mkdir(exist_ok=True)
                    atomic_write(cached, result, parents=False)
                atomic_write(capture / "icon.json", json.dumps({"key": key, "found": bool(result)}),
                             parents=False)
                for old in cached.parent.glob("*.png"):
                    if old != cached:
                        old.unlink(missing_ok=True)  # made for files that have changed since
        return cached if result else None

    def create(self, title, proton="auto", internet=False):
        if not title.strip():
            raise ValueError("Give the sandbox a name")
        if any(c in proton for c in "\r\n\0") or "\0" in title:
            raise ValueError("Invalid sandbox name or runner path")
        stem = re.sub(r"[^a-z0-9._-]+", "-", title.lower()).strip(".-") or "game"
        self.root.mkdir(parents=True, exist_ok=True)
        # As sandbox-game does: desktop search is to skip what games write here.
        (self.root / ".trackerignore").touch()
        for index in range(1, 10000):
            name = stem if index == 1 else f"{stem}-{index}"
            capture = self.capture(name)
            # --delete keeps a sandbox's preferences, and a log from before
            # logs moved into the folder stays too: a new sandbox must not
            # pick up either under a reused name.
            if (self.config / "games" / name).exists() or self.old_log_path(name).exists():
                continue
            try:
                capture.mkdir()
                break
            except FileExistsError:
                continue
        else:
            raise ValueError("Too many sandboxes with this name")
        directory = capture / "game"
        directory.mkdir()
        entry = dict(name=name, title=title.strip(), kind="windows", directory=str(directory),
                     selection=str(directory), program="", arguments="")
        self.save_entry(entry)
        self.update_settings(name, {"proton": proton, "net": "1" if internet else "0",
                                    "wayland": "0", "host_x11": "0", "gamescope": "1"})
        return entry

    def detection_files(self):
        """Inputs shared by the batch. Follow the runtime search paths in
        sandbox-game-lib, including unpacked SDKs and explicit overrides."""
        yield self.helper("sandbox-game-lib")
        for var, helper in (("SANDBOX_GODOT_PACK", "sandbox-godot-pack"),
                            ("SANDBOX_KIRIKIRI_PREP", "sandbox-kirikiri-prep")):
            yield Path(os.environ.get(var) or self.helper(helper))
        home = Path.home()
        data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
        yield data / "kirikiri/krkrsdl3"
        if os.environ.get("KRKRSDL3"):
            yield Path(os.environ["KRKRSDL3"])
        if binary := shutil.which("krkrsdl3"):
            yield Path(binary)

        sdks, godot = [], []
        for base in (data, home / ".local/opt", home, Path("/opt")):
            sdks.extend(base.glob("renpy*"))
            godot.extend(base.glob("godot*"))
        if os.environ.get("RENPY_SDK_DIR"):
            sdks.append(Path(os.environ["RENPY_SDK_DIR"]))
        for sdk in sdks:
            yield sdk
            yield sdk / "renpy.sh"
            yield from self.renpy_files(sdk)
        if os.environ.get("GODOT_RUNTIME"):
            godot.append(Path(os.environ["GODOT_RUNTIME"]))
        for base in (data / "godot/templates", data / "godot/export_templates"):
            godot.extend(base.glob("*"))
        for folder in godot:
            yield folder
            yield from folder.glob("Godot_v*")
            for templates in (folder, folder / "templates"):
                yield templates / "version.txt"
                yield from templates.glob("linux_*")

    @staticmethod
    def renpy_files(folder):
        yield folder / "renpy/vc_version.py"
        yield folder / "renpy/__init__.py"
        for lib in (folder / "lib").glob(f"*linux-{os.uname().machine}"):
            yield lib
            yield lib / "renpy"
            yield from lib.glob("*.so*")
            yield from lib.glob("*/*.so*")

    def game_files(self, selection, directory):
        # Even extensionless files at the top can be Linux launchers. Avoid
        # walking the whole game tree on every load. Refresh library covers
        # deeper changes such as an executable added in a nested bin folder.
        folder = Path(directory)
        yield Path(selection)
        yield folder.resolve(strict=True)
        yield from folder.iterdir()
        for app in ("www", "package.nw"):
            yield folder / app / "index.html"
            yield folder / app / "package.json"
        yield folder / "data/startup.tjs"
        yield folder / "Resources/data/project.json"
        yield from self.renpy_files(folder)

    @staticmethod
    def fingerprint(files, seed=b""):
        digest = hashlib.sha256(seed)
        for path in sorted(files):
            try:
                info = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            digest.update(os.fsencode(path) + b"\0")
            digest.update(f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}\0".encode())
        return digest.digest()

    def _describe_chunked(self, pairs):
        """_describe_batch(PAIRS), in up to four balanced chunks run in
        parallel. A failed chunk gives None for its games and leaves the
        others alone; smaller lists keep the single call, and its errors."""
        if len(pairs) < 4:
            return self._describe_batch(pairs)
        chunks, start = [], 0
        size, extra = divmod(len(pairs), 4)
        for index in range(4):
            end = start + size + (index < extra)
            chunks.append(pairs[start:end])
            start = end
        answers = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(self._describe_batch, chunk) for chunk in chunks]
            for chunk, future in zip(chunks, futures):
                try:
                    answers.extend(future.result())
                except (OSError, subprocess.SubprocessError, ValueError):
                    answers.extend([None] * len(chunk))
        return answers

    def descriptions(self, pairs):
        """Return descriptions in order, batching only the cache misses.
        The cache is disposable. Never create or restore a capture for it."""
        if not pairs:
            return []
        try:
            overrides = [os.environ.get(var) for var in
                         ("RENPY_SDK_DIR", "GODOT_RUNTIME", "KRKRSDL3")]
            shared = self.fingerprint(self.detection_files(), json.dumps(overrides).encode())
        except OSError:
            return self._describe_chunked(pairs)
        results = [None] * len(pairs)
        missing = []
        for index, (selection, name) in enumerate(pairs):
            try:
                path = self.capture(name) / "detect.json"
                cache = read_json(path)
                info = cache.get("info")
                if cache.get("selection") == selection and isinstance(info, dict) \
                        and isinstance(info.get("directory"), str) and isinstance(info.get("engine"), str) \
                        and all(type(info.get(k)) is bool for k in ("renpy_x11", "dotnet", "can_proton")):
                    files = self.game_files(selection, info["directory"])
                    if cache.get("key") == self.fingerprint(files, shared).hex():
                        results[index] = info
                        continue
            except (OSError, RuntimeError, ValueError):
                pass
            missing.append(index)
        if missing:
            with timed(f"engine detection ({len(missing)} of {len(pairs)} games)"):
                answers = self._describe_chunked([pairs[i] for i in missing])
            for index, info in zip(missing, answers):
                results[index] = info
                if info is None:
                    continue
                selection, name = pairs[index]
                try:
                    path = self.capture(name) / "detect.json"
                    files = self.game_files(selection, info["directory"])
                    key = self.fingerprint(files, shared).hex()
                    atomic_write(path, json.dumps(dict(key=key, selection=selection, info=info)), parents=False)
                except (OSError, RuntimeError, ValueError):
                    pass
        return results

    def _describe_batch(self, pairs):
        """Describe (selection, name) pairs in order, returning None on failure.
        One bash process sources sandbox-game-lib once, takes the pairs
        NUL-separated on stdin (however long they are), and answers with
        six NUL-separated fields per game on stdout, so odd folder names
        survive."""
        if not pairs:
            return []
        if any("\0" in field for pair in pairs for field in pair):
            raise ValueError("Invalid game selection or name")
        # Each game runs in its own set -e subshell, holding no game state
        # for the next and with stdin from /dev/null, so nothing it does can
        # take the next pair. Its status is read afterwards: -e is ignored
        # in a condition, however it is set inside the subshell.
        script = r'''
. "$1" || exit 1
while IFS= read -r -d '' selection && IFS= read -r -d '' name; do
    (
        set -e
        resolve_selection "$selection"
        NAME="$name"
        game_engine "$selection" auto
        renpy=0; dotnet=0; windows=0
        if renpy_without_wayland "$R_GAMEDIR"; then renpy=1; fi
        if godot_without_wayland "$R_GAMEDIR"; then renpy=1; fi
        if is_dotnet "$R_GAMEDIR"; then dotnet=1; fi
        if has_windows_exe "$R_GAMEDIR"; then windows=1; fi
        printf '1\0%s\0%s\0%s\0%s\0%s\0' "$R_GAMEDIR" "$R_ENGINE" "$renpy" "$dotnet" "$windows"
    ) </dev/null
    status=$?
    if [ "$status" -ne 0 ]; then
        printf '0\0\0\0\0\0\0'
    fi
done
'''
        result = subprocess.run(
            ["bash", "-c", script, "describe", str(self.helper("sandbox-game-lib"))],
            input=b"".join(os.fsencode(field) + b"\0"
                           for pair in pairs for field in pair),
            check=True, capture_output=True, timeout=20 * len(pairs))
        fields = result.stdout.split(b"\0")
        if len(fields) != 6 * len(pairs) + 1 or fields[-1]:
            raise ValueError("Incomplete game descriptions")
        described = []
        for index in range(len(pairs)):
            group = fields[index * 6:(index + 1) * 6]
            if group[0] != b"1":
                described.append(None)
                continue
            described.append(dict(
                directory=os.fsdecode(group[1]), engine=os.fsdecode(group[2]),
                renpy_x11=group[3] == b"1", dotnet=group[4] == b"1",
                can_proton=group[5] == b"1"))
        return described

    def describe(self, selection, name):
        """Use the same engine detection as the file manager, without a GUI."""
        info = self.descriptions([(str(selection), name)])[0]
        if info is None:
            raise subprocess.CalledProcessError(1, "describe")
        return info

    def add_existing(self, selection, name=None):
        selection = safe_resolve(selection, strict=True)
        if selection is None:
            raise ValueError("The selected game folder is not available")
        info = self.describe(selection, name or "unused")
        if not info["engine"]:
            raise ValueError("No supported game was found. Select its launcher or game folder.")
        if name is None:
            name = subprocess.run([str(self.backend), "--print-name", info["directory"]],
                                  check=True, capture_output=True, text=True, timeout=10).stdout.strip()
            stem = name
            index = 1
            while self.capture(name).exists():
                capture = self.capture(name)
                prior = read_json(capture / "manager.json") or read_json(capture / "source.json")
                directory = prior.get("directory", "")
                prior_folder = safe_resolve(directory) if directory else None
                info_folder = safe_resolve(info["directory"])
                if not directory or (prior_folder is not None and prior_folder == info_folder):
                    if prior.get("kind") == "windows":
                        return {**prior, "name": name}
                    break
                index += 1
                name = f"{stem}-{index}"
        capture = self.capture(name)
        prior = read_json(capture / "manager.json")
        entry = dict(prior, name=name, title=prior.get("title", Path(info["directory"]).name),
                     kind="existing", selection=str(selection), directory=info["directory"],
                     program="", arguments="", engine=info["engine"],
                     volume=str(mount_point(info["directory"])))
        entry["title"] = self.display_title(entry)
        # Importing a new game is what makes its capture, unlike a write that
        # may find the sandbox deleted meanwhile.
        with self.lock:
            capture.mkdir(parents=True, exist_ok=True)
            self.save_entry(entry)
        return entry

    def settings(self, name):
        defaults = read_settings(self.config / "defaults")
        own = read_settings(self.config / "games" / name)
        # As cfg_wayland_x11: split display goes with the file that chose the display.
        if own.keys() & {"wayland", "gamescope", "host_x11"}:
            defaults.pop("wayland_x11", None)
        # As cfg_isolation: isolation and legacy virtual_gpu resolve per scope.
        if own.keys() & {"isolation", "virtual_gpu"}:
            defaults.pop("isolation", None)
            defaults.pop("virtual_gpu", None)
        return {**defaults, **own}

    def uid_backend(self, name):
        """The uid backend sandbox-game keeps for a sandbox while nothing chooses one."""
        capture = self.capture(name)
        try:
            if (capture / "uid").is_file():
                return "1"
            if (capture / "managed-uid").is_file():
                return "systemd"
        except OSError:
            pass
        return ""

    def scope_settings(self, name, defaults=False):
        """One file's own values, for editors that write back to that file."""
        if not defaults:
            self.capture(name)
        return read_settings(self.config / "defaults" if defaults else self.config / "games" / name)

    def update_settings(self, name, changes, defaults=False):
        if not defaults:
            self.capture(name)
        path = self.config / "defaults" if defaults else self.config / "games" / name
        values = read_settings(path)
        for key, value in changes.items():
            if not re.fullmatch(r"[a-z][a-z_0-9]*", key) or not isinstance(value, str) \
                    or any(c in value for c in "\r\n\0"):
                raise ValueError("Settings cannot contain line breaks")
            values[key] = value
        atomic_write(path, "# sandbox-game preferences\n" + "".join(
            f"{key}={value}\n" for key, value in values.items()))

    def shared(self, name, function, *args):
        """Run sandbox-game-lib code, so preferences mean what they do in the file manager."""
        if name is not None:
            self.capture(name)
        script = ('set -uo pipefail\n. "$1"\n'
                  'CFGDIR="$2" NAME="$3" SANDBOX="$4"\nshift 4\n' + function)
        return subprocess.run(["bash", "-c", script, "shared", str(self.helper("sandbox-game-lib")), str(self.config), name or "",
                               str(self.backend), *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=20)

    def save_preferences(self, name, result):
        if name is None and result.get("scope") != "all":
            raise ValueError("Choose a game to save or clear its settings")
        saved = self.shared(name, 'prefs_save "$1"', json.dumps(result))
        if saved.returncode:
            raise ValueError(saved.stderr.strip() or "Cannot save preferences")

    def protons(self):
        result = subprocess.run([str(self.backend), "--list-proton"], capture_output=True,
                                check=True, text=True, timeout=10)
        return result.stdout.splitlines()

    def nwjs_versions(self):
        result = subprocess.run([str(self.backend), "--list-nwjs"], capture_output=True,
                                check=True, text=True, timeout=10)
        return result.stdout.splitlines()

    # ---- Godot runtimes and Ren'Py SDKs, through sandbox-get-runtime ----------
    # It finds and downloads them as sandbox-game looks for them; the manager
    # only shows its answers.

    def runtime_tool(self):
        for path in (self.backend.with_name("sandbox-get-runtime"),
                     self.home / ".local/bin/sandbox-get-runtime"):
            if path.is_file():
                return path
        raise ValueError("sandbox-get-runtime is not installed; run install.sh again")

    def runtime_tool_run(self, *args, timeout=60):
        env = dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.data))
        return subprocess.run([str(self.runtime_tool()), *args], capture_output=True, text=True,
                              errors="replace", env=env, timeout=timeout)

    @staticmethod
    def runtime_tool_error(result):
        lines = [line for line in result.stderr.splitlines() if line.strip()]
        message = lines[-1] if lines else f"sandbox-get-runtime failed (exit {result.returncode})"
        return message.removeprefix("sandbox-get-runtime: ")

    def engine_runtimes(self):
        """Installed Godot runtimes and Ren'Py SDKs, as dicts: engine, version,
        status, kind, folder, removable."""
        with timed("installed runtimes"):
            result = self.runtime_tool_run("--list")
        if result.returncode:
            raise RuntimeError(self.runtime_tool_error(result))
        found = []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) == 6:
                engine, version, status, kind, folder, removable = fields
                found.append(dict(engine=engine, version=version, status=status, kind=kind,
                                  folder=folder, removable=removable == "1"))
        return found

    def may_need_runtime(self, entry, runtime):
        """Whether a game shown as running with RUNTIME could run natively on a
        runtime sandbox-get-runtime downloads: a Windows-only Ren'Py or Godot
        game, or a KiriKiri game under Proton. runtime_need tells for sure."""
        if runtime in (self.RENPY_PROTON, self.GODOT_PROTON):
            return True
        return runtime == self.RUNTIMES["proton"] and bool(entry.get("directory")) \
            and self.is_kirikiri(entry["directory"])

    def runtime_need(self, entry):
        """For a Windows-only Ren'Py or Godot game, or a KiriKiri game krkrsdl3
        can read: {engine, version, reason, installed}, where reason says why it
        cannot run natively and installed is the runtime found. None for any
        other game, or one not found."""
        directory = entry.get("directory")
        if not directory or not Path(directory).is_dir():
            return None
        with timed("runtime requirements"):
            result = self.runtime_tool_run("--needs", "--", directory)
        if result.returncode == 3:
            return None
        if result.returncode:
            raise RuntimeError(self.runtime_tool_error(result))
        engine, version, reason, installed = (result.stdout.rstrip("\n").split("\t") + [""] * 4)[:4]
        return dict(engine=engine, version=version, reason=reason, installed=installed)

    @staticmethod
    def runtime_key(engine, version):
        """(engine, version) as sandbox-get-runtime resolves it, so that every
        way of naming one runtime is the same download: Godot 4.3, 4.3.0 and
        4.3-stable; Ren'Py 8.3.7 and 8.3.7.24061811. A version it would reject
        stays as typed."""
        version = version.strip()
        if engine == "godot":
            # The same ASCII and bounded digits sandbox-get-runtime reads, so
            # a long or non-ASCII number is left as typed rather than crashing
            # the window with an integer conversion limit.
            match = re.fullmatch(
                r"([0-9]{1,9})\.([0-9]{1,9})(?:\.([0-9]{1,9}))?"
                r"(?:[-.]([A-Za-z][A-Za-z0-9]*))?", version)
            if match:
                major, minor, patch, status = match.groups()
                status = (status or "stable").lower()
                version = f"{int(major)}.{int(minor)}" + (f".{int(patch)}" if int(patch or 0) else "") \
                    + (f"-{status}" if status != "stable" else "")
        elif engine == "renpy" and re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,9}){1,3}", version):
            version = ".".join((version.split(".") + ["0", "0"])[:3])
        elif engine == "kirikiri":
            # One engine, and only ever its latest release: one download.
            version = "-"
        return engine, version

    def download_runtime(self, engine, version, progress=None):
        """Download a Godot runtime, a Ren'Py SDK or krkrsdl3's latest release
        (VERSION is not used). PROGRESS(done, total, text) is called from this
        thread: with byte counts (total 0 while unknown), or with what the
        download is doing now."""
        if engine not in ("godot", "renpy", "kirikiri"):
            raise ValueError(f"unknown engine: {engine}")
        what = [engine] if engine == "kirikiri" else [engine, version]
        env = dict(os.environ, HOME=str(self.home), XDG_DATA_HOME=str(self.data))
        with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as errors:
            with self.download_lock:
                if self.downloads_stopped:
                    raise RuntimeError("the manager is closing")
                process = subprocess.Popen([str(self.runtime_tool()), "--progress", *what],
                                           stdout=subprocess.PIPE, stderr=errors, text=True,
                                           errors="replace", env=env)
                self.download_processes.add(process)
            try:
                with process:
                    try:
                        for line in process.stdout:
                            line = line.strip()
                            words = line.split()
                            if len(words) == 3 and words[0] == "progress" \
                                    and words[1].isdigit() and words[2].isdigit():
                                if progress:
                                    progress(int(words[1]), int(words[2]), None)
                            elif line and progress:
                                progress(None, None, line)
                    except BaseException:
                        # Leaving the block only waits for the child, which would
                        # keep downloading after the failure.
                        self.end_download(process)
                        raise
                    code = process.wait()
                    if code:
                        errors.seek(0)
                        raise RuntimeError(self.runtime_tool_error(
                            subprocess.CompletedProcess([], code, "", errors.read())))
            finally:
                with self.download_lock:
                    self.download_processes.discard(process)

    @staticmethod
    def end_download(process, patience=3):
        """SIGTERM a download's child, and SIGKILL it if it is still there after PATIENCE seconds."""
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(patience)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def stop_downloads(self):
        """End every running download and refuse new ones: for quitting."""
        with self.download_lock:
            self.downloads_stopped = True
            processes = list(self.download_processes)
        # One SIGTERM each: a child needs it only to stop reading and clean up
        # its staging folder, which a second one would interrupt.
        for process in processes:
            if process.poll() is None:
                process.terminate()
        deadline = time.monotonic() + 2
        for process in processes:
            if process.poll() is not None:
                continue
            try:
                process.wait(max(deadline - time.monotonic(), 0))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def remove_runtime(self, folder):
        result = self.runtime_tool_run("--remove", "--", str(folder))
        if result.returncode:
            raise RuntimeError(self.runtime_tool_error(result))

    def running(self):
        """Ask the existing namespace-aware process scanner, never trust metadata."""
        attach = self.backend.with_name("sandbox-attach")
        result = subprocess.run([str(attach), "--list"], capture_output=True, text=True,
                                check=True, timeout=10)
        return {line.split()[0] for line in result.stdout.splitlines()[1:] if line.split()}

    def flags(self, entry):
        """The file-manager launcher's own translation, for a program run under Proton."""
        result = self.shared(entry["name"], 'GAMEDIR="$1" APPDIR="" PROTON=1 MKXP=0 PGMMV=0 ALLOW_MANGOHUD=1\n'
                             'pref_flags\nprintf "%s\\0" "${FLAG[@]}"\n', entry.get("directory", ""))
        if result.returncode:
            raise ValueError(result.stderr.strip() or "Cannot read this sandbox's settings")
        return [str(self.backend), *result.stdout.split("\0")[:-1]]

    def user_dirs(self):
        """{"DESKTOP": path, ...} as set in user-dirs.dirs."""
        try:
            text = (self.config.parent / "user-dirs.dirs").read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        folders = {}
        for match in re.finditer(r'^\s*XDG_([A-Z]+)_DIR="([^"\n]*)"', text, re.M):
            value = match[2]
            if value == "$HOME" or value.startswith("$HOME/"):
                home = safe_resolve(self.home)
                value = str(home if home is not None else self.home) + value[len("$HOME"):]
            if value.startswith("/"):
                folders[match[1]] = Path(value)
        return folders

    def shared_folder(self, folder):
        """Folders that collect unrelated files: home, its parents and the XDG user folders."""
        folder = safe_resolve(folder)
        if folder is None:
            return True  # fail closed: do not bind a folder that cannot be checked
        home = safe_resolve(self.home)
        if home is None:
            return True
        if home.is_relative_to(folder) or folder in (Path("/tmp"), Path("/var/tmp")):
            return True
        folders = {home / name for name in ("Desktop", "Documents", "Downloads", "Music", "Pictures",
                                            "Public", "Templates", "Videos")}
        folders.update(self.user_dirs().values())
        for path in folders:
            resolved = safe_resolve(path)
            if resolved is not None and folder == resolved:
                return True
        return False

    def desktop_folder(self):
        """The desktop folder, or None without one. Never created here: a
        desktop set to home, as user-dirs.dirs turns it off, is none either."""
        folder = self.desktop or self.user_dirs().get("DESKTOP", self.home / "Desktop")
        try:
            resolved = folder.resolve()
            home = self.home.resolve()
            if folder.is_dir() and resolved != home:
                return folder
        except (OSError, RuntimeError):
            pass
        return None

    def shortcut_path(self, name, where):
        self.capture(name)
        if where == "menu":
            return self.data / "applications" / f"sandbox-game-{name}.desktop"
        if where == "desktop":
            folder = self.desktop_folder()
            if folder is None:
                raise ValueError("There is no desktop folder to place a shortcut in")
            return folder / f"sandbox-game-{name}.desktop"
        raise ValueError("Unknown shortcut location")

    def shortcuts(self, name):
        """{"menu": bool, "desktop": bool}: which shortcuts to this sandbox exist."""
        found = {}
        for where in self.SHORTCUTS:
            try:
                path = self.shortcut_path(name, where)
                found[where] = path.is_file() and not (where == "menu" and self.hidden_entry(path))
            except ValueError:
                found[where] = False
        return found

    # What runs each engine sandbox-game-lib's game_engine names, as the library
    # shows it. The engine family only: XP, VX and VX Ace all go to mkxp-z, and
    # MV and MZ to NW.js, without the launcher telling them apart.
    RUNTIMES = {"nwjs": "RPG Maker MV/MZ · NW.js", "mkxp": "RPG Maker XP/VX/VX Ace · mkxp-z",
                "pgmmv": "Pixel Game Maker MV · Linux player", "native": "Linux program",
                "proton": "Windows program · Proton", "kiri": "KiriKiri · krkrsdl3"}
    # A native game that is Ren'Py runs its own Linux build through its .sh.
    # Told apart here rather than as an engine of its own: the launcher runs it
    # like any other native game. One released for Windows only runs natively
    # on the Linux runtime of its version's SDK, once that is unpacked.
    RENPY = "Ren'Py · Linux build"
    RENPY_SDK = "Ren'Py · Linux runtime from its SDK"
    RENPY_PROTON = "Ren'Py · Windows build · Proton"
    GODOT = "Godot · Linux runtime"
    GODOT_PROTON = "Godot · Windows build · Proton"

    @staticmethod
    def is_renpy(directory):
        """Ren'Py's engine folder beside the game's scripts, as every Ren'Py
        distribution has them at its top."""
        try:
            folder = Path(directory)
            return (folder / "renpy").is_dir() and (folder / "game").is_dir()
        except (OSError, ValueError):
            return False

    @classmethod
    def is_renpy_windows_only(cls, directory):
        """Ren'Py without a Linux runtime (lib/*linux-ARCH) or .sh of its own,
        which sandbox-game-lib's renpy_windows_only checks in full."""
        try:
            folder = Path(directory)
            return cls.is_renpy(folder) and not any(
                path.is_dir() for path in (folder / "lib").glob(f"*linux-{os.uname().machine}")) \
                and not any(path.is_file() for path in folder.glob("*.sh"))
        except (OSError, ValueError):
            return False

    # sandbox-game-lib's LOCALE_EMULATOR: beside a game, never the game.
    LOCALE_EMULATOR = re.compile(r"(LELauncher|LEProc|LEGUI|LEUpdater|LEInstaller)[.]exe", re.I)

    @staticmethod
    def kirikiri_files(directory):
        """An .xp3 archive at the top of DIRECTORY, or a loose startup.tjs at
        the top or in data/."""
        try:
            folder = Path(directory)
            if (folder / "startup.tjs").is_file() or (folder / "data" / "startup.tjs").is_file():
                return True
            with os.scandir(folder) as entries:
                return any(entry.name.lower().endswith(".xp3") and entry.is_file(follow_symlinks=False)
                           for entry in entries)
        except (OSError, ValueError):
            return False

    @classmethod
    def is_kirikiri(cls, directory):
        """A KiriKiri game. Whether krkrsdl3 runs it or Proton depends on what
        is installed."""
        return cls.kirikiri_dir(directory) is not None

    @classmethod
    def kirikiri_dir(cls, directory):
        """The folder with a KiriKiri game's files, as sandbox-game-lib's
        is_kirikiri finds it: DIRECTORY, or the only folder below that has
        them, with no .exe but Locale Emulator's beside it. Else None."""
        if cls.kirikiri_files(directory):
            return Path(directory)
        try:
            with os.scandir(directory) as entries:
                entries = list(entries)
            if any(entry.name.lower().endswith(".exe") and entry.is_file(follow_symlinks=False)
                   and not cls.LOCALE_EMULATOR.fullmatch(entry.name) for entry in entries):
                return None
            found = [Path(entry.path) for entry in entries
                     if entry.is_dir(follow_symlinks=False) and cls.kirikiri_files(entry.path)]
            return found[0] if len(found) == 1 else None
        except (OSError, ValueError):
            return None

    # sandbox-game-lib's NATIVE_JUNK: helpers that never make a game native.
    NATIVE_JUNK = re.compile(r"createdump|crashpad|chrome-sandbox|chrome_sandbox|crashhandler"
                             r"|crashreport|\.debug$|uninstall", re.I)
    ELF_MACHINES = {"x86_64": 62, "aarch64": 183, "riscv64": 243, "ppc64le": 21,
                    "i686": 3, "i386": 3}

    @staticmethod
    def read_regular(path, offset, size):
        """SIZE bytes at OFFSET (from the end when negative) of a regular
        file, never through a link or from a FIFO; b"" otherwise."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            return b""
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return b""
            start = info.st_size + offset if offset < 0 else offset
            return os.pread(fd, size, start) if start >= 0 else b""
        except OSError:
            return b""
        finally:
            os.close(fd)

    @classmethod
    def has_linux_program(cls, folder, files):
        """Whether FILES at the top of FOLDER hold a Linux program that makes
        the game a native one, as native_binaries says: an ELF executable for
        this machine (or its 32-bit side), not a library or a known helper,
        and beside Windows programs only one named as one of them (or as a
        .NET program's runtimeconfig.json)."""
        host = cls.ELF_MACHINES.get(os.uname().machine)
        machines = {host, 3} if host == 62 else {host}
        stems = {re.sub(r"(?i)\.exe$", "", name).casefold() for name in files
                 if name.casefold().endswith(".exe")}
        if stems:
            stems |= {name[:-len(".runtimeconfig.json")].casefold() for name in files
                      if name.endswith(".runtimeconfig.json")}
        for name in files:
            if name.endswith(".sh") or name.casefold().endswith((".exe", ".dll")) \
                    or name.endswith(".so") or ".so." in name or cls.NATIVE_JUNK.search(name):
                continue
            if stems and name.casefold() not in stems \
                    and name.rsplit(".", 1)[0].casefold() not in stems:
                continue
            header = cls.read_regular(folder / name, 0, 64)
            if len(header) < 52 or header[:4] != b"\x7fELF" or header[4] not in (1, 2) \
                    or header[5] not in (1, 2) or header[6] != 1:
                continue
            # A whole header: 52 bytes for a 32-bit ELF, 64 for a 64-bit one,
            # as sandbox-game-lib's elf_programs requires.
            if len(header) < (52 if header[4] == 1 else 64):
                continue
            width = 4 if header[4] == 1 else 8
            order = "little" if header[5] == 1 else "big"
            kind = int.from_bytes(header[16:18], order)
            machine = int.from_bytes(header[18:20], order)
            if kind in (2, 3) and int.from_bytes(header[24:24 + width], order) \
                    and host is not None and machine in machines:
                return True
        return False

    @classmethod
    def is_godot_windows_only(cls, directory):
        """A Godot Windows export: NAME.pck with the pack magic beside a
        same-stem NAME.exe, or a pack embedded at the end of NAME.exe, and no
        Linux .sh or program of its own. The cheap form of sandbox-game-lib's
        godot_windows_only, for every refresh."""
        try:
            folder = Path(directory)
            files = []
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            files.append(entry.name)
                    except OSError:
                        continue
            # As sandbox-game-lib's native_scripts and native_binaries.
            if any(name.endswith(".sh") for name in files) or cls.has_linux_program(folder, files):
                return False
            exes = {name[:-4].casefold() for name in files
                    if name.casefold().endswith(".exe")
                    and not name.casefold().endswith(".console.exe")}
            for name in files:
                if not name.casefold().endswith(".pck") or name[:-4].casefold() not in exes:
                    continue
                head = cls.read_regular(folder / name, 0, 4)
                if head == b"GDPC":
                    return True
            for name in files:
                if not name.casefold().endswith(".exe") \
                        or name.casefold().endswith(".console.exe"):
                    continue
                if cls.read_regular(folder / name, -4, 4) == b"GDPC":
                    return True
        except (OSError, ValueError):
            return False
        return False

    def runtime(self, entry):
        """What Play starts the game with, or "" while that is unknown."""
        return self.runtimes([entry])[0]

    def runtimes(self, entries):
        """Look up runtime-dependent games and older captures together.
        Like uses_proton, an explicit launch_with=proton wins. Run off GTK."""
        checks, candidates = {}, []
        for entry in entries:
            name = entry["name"]
            if entry.get("kind") == "windows" or self.settings(name).get("launch_with") == "proton":
                continue
            engine = entry.get("engine")
            folder = entry.get("directory")
            windows_renpy = bool(folder) and self.is_renpy_windows_only(folder)
            windows_godot = bool(folder) and self.is_godot_windows_only(folder)
            kirikiri = engine in ("kiri", "proton") and bool(folder) and self.is_kirikiri(folder)
            checks[name] = windows_renpy, windows_godot, kirikiri
            if not engine or windows_renpy or windows_godot or kirikiri:
                candidates.append(entry)

        engines = self.detect_engines(candidates)
        return [self.runtime_label(entry, checks[entry["name"]], engines.get(entry["name"]))
                if entry["name"] in checks else self.RUNTIMES["proton"] for entry in entries]

    def runtime_label(self, entry, checks, detected):
        windows_renpy, windows_godot, kirikiri = checks
        engine = entry.get("engine", "")
        # A KiriKiri game without an .exe loses its label with krkrsdl3.
        # A failed check (None) leaves the saved engine alone.
        if detected is not None and (detected or (kirikiri and engine == "kiri")) and detected != engine:
            engine = detected
            try:
                self.update_entry(entry["name"], engine=engine)
                # Overview, shortcuts and uses_proton read the held copy next.
                entry["engine"] = engine
            except (OSError, RuntimeError, ValueError):
                pass
        if windows_renpy and engine in ("native", "proton"):
            return self.RENPY_SDK if engine == "native" else self.RENPY_PROTON
        if windows_godot and engine in ("native", "proton"):
            return self.GODOT if engine == "native" else self.GODOT_PROTON
        if engine == "native" and entry.get("directory") and self.is_renpy(entry["directory"]):
            return self.RENPY
        return self.RUNTIMES.get(engine, "")

    def proton_runtime(self, runtime):
        """Whether RUNTIME, as runtime() names it, is a Proton one."""
        return runtime in (self.RUNTIMES["proton"], self.RENPY_PROTON, self.GODOT_PROTON)

    def uses_proton(self, entry):
        if entry.get("kind") == "windows" or entry.get("engine") == "proton" \
                or self.settings(entry["name"]).get("launch_with") == "proton":
            return True
        # A saved engine already says this is not Proton. Only older captures
        # without one need detection, and what it finds is remembered so
        # shortcuts do not run it again on every refresh.
        if entry.get("engine"):
            return False
        selection = entry.get("selection", "")
        try:
            if selection and Path(selection).exists():
                engine = self.describe(selection, entry["name"]).get("engine", "")
                if engine:
                    with self.lock:
                        self.update_entry(entry["name"], engine=engine)
                return engine == "proton"
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # An unavailable game or failed detection must not block shortcuts.
            pass
        return False

    def kept_prefix_data(self, name):
        """The folders where removing the Windows prefix kept files it did not
        know (prefix-userdata, prefix-userdata-2, ...), in that order."""
        try:
            found = [path for path in self.capture(name).iterdir()
                     if re.fullmatch(r"prefix-userdata(-[0-9]+)?", path.name)
                     and not path.is_symlink() and path.is_dir()]
        except (OSError, ValueError):
            return []
        return sorted(found, key=lambda path: int(path.name.rpartition("-")[2])
                      if path.name[-1].isdigit() else 1)

    def prefix_obsolete(self, entry, runtime=None):
        """Whether a Windows prefix is left from when this game ran under
        Proton although it now runs natively. RUNTIME, when already known,
        saves detecting it again. Cheap, and never raises."""
        try:
            capture = self.capture(entry["name"])
            compat = capture / "compat"
            prefix = compat / "pfx"
            if compat.is_symlink() or not compat.is_dir() \
                    or prefix.is_symlink() or not prefix.is_dir():
                return False
            if entry.get("kind") == "windows" \
                    or str(entry.get("program") or "").startswith("/compat"):
                return False
            # What runs it now, detected again where that can change -- not
            # the engine saved before, which a runtime installed since has
            # made stale. A launch_with=proton setting comes out as Proton.
            if runtime is None:
                runtime = self.runtime(entry)
            return bool(runtime) and runtime not in (
                self.RUNTIMES["proton"], self.RENPY_PROTON, self.GODOT_PROTON)
        except OSError:
            return False

    def manager_command(self):
        """Path to sandbox-manager for desktop shortcuts: beside sandbox-game
        when installed, or under src/ui/ when running from a checkout."""
        for candidate in (self.backend.with_name("sandbox-manager"),
                          self.backend.parent / "ui" / "sandbox-manager"):
            if candidate.exists():
                return candidate
        return self.backend.with_name("sandbox-manager")

    def shortcut_text(self, entry, icon=None):
        manager = self.manager_command()
        match = window_class(entry)
        classes = []
        if match:
            classes = ["StartupWMClass=" + desktop_string(match),
                       self.CLASS_MARKER + "=" + desktop_string(match)]
        elif self.uses_proton(entry):
            classes = ["StartupWMClass=steam_app_" + entry["name"]]
        return "".join(line + "\n" for line in (
            "[Desktop Entry]", "Type=Application",
            "Name=" + desktop_string(entry["title"]),
            "Comment=Play in its sandbox",
            "Exec=" + desktop_exec_argument(str(manager)) + " --launch " + entry["name"],
            # Hidden from menus once the manager is uninstalled.
            "TryExec=" + desktop_string(str(manager)),
            "Icon=" + desktop_string(str(icon) if icon else "applications-games"),
            "Terminal=false", "Categories=Game;", *classes))

    # Kept up to date in a shortcut that exists; anything else in it, such as
    # a StartupWMClass added by hand, is the user's.
    MANAGED_KEYS = ("Name", "Exec", "TryExec", "Icon")
    # Remember the exact class written from Game details. A later manual
    # edit takes precedence, even when the setting is changed or cleared.
    CLASS_MARKER = "X-RunInSandbox-WindowClass"

    def merged_shortcut(self, current, text, name):
        """TEXT's managed keys over CURRENT, a shortcut as it is now, and its
        added keys where CURRENT has none. An icon set by hand stays: only the
        generic one or a cached one is replaced."""
        lines = current.splitlines()
        start = next((i for i, line in enumerate(lines) if line.strip() == "[Desktop Entry]"), None)
        if start is None:
            return text
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
        generated = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        wanted = {key: value for key, value in generated.items() if key in self.MANAGED_KEYS}
        icons = self.capture(name) / "icons"
        body = lines[start + 1:end]
        previous = next((line.partition("=")[2] for line in body
                         if line.startswith(self.CLASS_MARKER + "=")), None)
        group, seen = [], set()
        for line in body:
            key, sep, value = line.partition("=")
            key = key.strip()
            if sep and key == self.CLASS_MARKER:
                continue
            if sep and key == "StartupWMClass":
                if value == previous or (self.CLASS_MARKER in generated and value == "steam_app_" + name):
                    continue
                seen.add(key)
                seen.add(self.CLASS_MARKER)
            if not sep or key not in wanted or line.lstrip().startswith("#"):
                group.append(line)
            elif key in seen:
                continue                  # a duplicate key makes the entry invalid
            else:
                seen.add(key)
                value = value.strip()
                ours = key != "Icon" or value in ("", "applications-games") or Path(value).parent == icons
                group.append(f"{key}={wanted[key]}" if ours else line)
        # Missing ones go before the blank lines that end the group.
        at = len(group)
        while at and not group[at - 1].strip():
            at -= 1
        group[at:at] = [f"{key}={value}" for key, value in generated.items()
                        if key in (*self.MANAGED_KEYS, "StartupWMClass", self.CLASS_MARKER) and key not in seen]
        return "".join(line + "\n" for line in lines[:start + 1] + group + lines[end:])

    def write_shortcut(self, path, text, where, name):
        """Write or update the shortcut at PATH; whether it was written."""
        if path.is_file() and not path.is_symlink():
            current = path.read_text(encoding="utf-8", errors="replace")
            text = self.merged_shortcut(current, text, name)
            if current == text:
                return False
        atomic_write(path, text, mode=0o755 if where == "desktop" else 0o644)
        return True

    @staticmethod
    def mark_trusted(path):
        # Desktops start only executable launchers there, GNOME's only trusted ones too.
        try:
            subprocess.run(["gio", "set", "--", str(path), "metadata::trusted", "true"],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass

    def set_shortcut(self, name, where, enabled, icon=None):
        path = self.shortcut_path(name, where)
        written = False
        if enabled:
            text = self.shortcut_text(self.entry(name), icon)
            with self.lock:
                if not self.capture(name).is_dir():
                    return  # the sandbox was deleted before this refresh
                # The hidden entry in its place is replaced, not merged into.
                if where == "menu" and self.hidden_entry(path):
                    path.unlink(missing_ok=True)
                written = self.write_shortcut(path, text, where, name)
        else:
            with self.lock:
                path.unlink(missing_ok=True)
            text = self.shortcut_text(self.entry(name), icon)
        if written and where == "desktop":
            self.mark_trusted(path)
        self.refresh_taskbar_entry(name, text)

    # Marks a hidden taskbar entry, which takes the applications-menu
    # shortcut's place while there is none.
    HIDDEN_KEY = "X-RunInSandbox-Hidden=true"

    def taskbar_path(self, name):
        # The menu shortcut's own path: desktops look a sandbox's app ID up
        # as a desktop file ID, which for a file in a subfolder of
        # applications/ takes in the folder's name (GNOME, unlike KDE).
        return self.shortcut_path(name, "menu")

    def legacy_taskbar_path(self, name):
        """Where hidden entries were kept before, removed wherever met."""
        self.capture(name)
        return self.data / "applications/run-in-sandbox/taskbar" / f"sandbox-game-{name}.desktop"

    def remove_legacy_taskbar_entry(self, name):
        path = self.legacy_taskbar_path(name)
        path.unlink(missing_ok=True)
        for folder in (path.parent, path.parent.parent):
            try:
                folder.rmdir()
            except OSError:
                break                       # still holds others, or never was

    def hidden_entry(self, path):
        """Whether PATH is a hidden taskbar entry rather than a shortcut."""
        try:
            return path.is_file() and not path.is_symlink() and self.HIDDEN_KEY in \
                path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return False

    def refresh_taskbar_entry(self, name, text):
        """Provide window matching without a visible applications-menu shortcut."""
        with self.lock:
            self.remove_legacy_taskbar_entry(name)
            path = self.taskbar_path(name)
            # Every game has one: KDE names the windows of every sandbox that
            # has a security context after the entry's file name, as does
            # GNOME where its Mutter has them, and the private satellite
            # names them so on any desktop.
            if (path.exists() or path.is_symlink()) and not self.hidden_entry(path):
                return
            if not self.capture(name).is_dir():
                return  # an icon request may finish after the sandbox was deleted
            # These entries are entirely generated; visible shortcuts keep their
            # hand-written fields through write_shortcut's merge instead.
            text += "NoDisplay=true\n" + self.HIDDEN_KEY + "\n"
            if path.is_file() and path.read_text(encoding="utf-8", errors="replace") == text:
                return
            atomic_write(path, text, mode=0o644)

    def refresh_shortcuts(self, entry, icon=None):
        """Update visible shortcuts and maintain the hidden window-matching entry."""
        text = self.shortcut_text(entry, icon)
        marked = []
        with self.lock:
            if not self.capture(entry["name"]).is_dir():
                return  # the sandbox was deleted since the icon was requested
            for where, present in self.shortcuts(entry["name"]).items():
                if not present:
                    continue
                path = self.shortcut_path(entry["name"], where)
                if self.write_shortcut(path, text, where, entry["name"]) and where == "desktop":
                    marked.append(path)
            self.refresh_taskbar_entry(entry["name"], text)
        for path in marked:
            self.mark_trusted(path)

    def remove_shortcuts(self, name):
        with self.lock:
            self.remove_legacy_taskbar_entry(name)
            if self.hidden_entry(self.taskbar_path(name)):
                self.taskbar_path(name).unlink(missing_ok=True)
            for where, present in self.shortcuts(name).items():
                if present:
                    self.shortcut_path(name, where).unlink(missing_ok=True)

    def installer_binds(self, installer):
        """Read-only installer media, never a whole home or downloads folder."""
        folder = installer.parent
        # Anyone may drop a file beside an installer in /tmp or another
        # world-writable folder, so there only the chosen file is mounted.
        try:
            world_writable = bool(folder.stat().st_mode & stat.S_IWOTH)
        except OSError:
            world_writable = True
        if world_writable or folder in (Path("/tmp"), Path("/var/tmp")):
            return ["--ro", str(installer), "/installer/" + installer.name]
        if not self.shared_folder(folder):
            return ["--ro", str(folder), "/installer"]
        # Only the installer and the files installers are known to need beside
        # them: split archives (setup-1.bin) and an MSI's external cabinets.
        parts = re.compile(re.escape(installer.stem) + r"-\d+\.bin", re.I)
        binds = []
        for path in sorted(folder.iterdir()):
            if path != installer and not parts.fullmatch(path.name) and not (
                    installer.suffix.lower() == ".msi" and path.suffix.lower() == ".cab"):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            binds += ["--ro", str(path), "/installer/" + path.name]
        return binds

    def command(self, entry, installer=None, tool=None, program=None):
        if entry["kind"] == "existing" and not installer and not tool and not program:
            selection = Path(entry["selection"])
            if not entry["selection"]:
                raise ValueError("The game folder is missing. Use Locate game to reconnect it.")
            if any(char in str(selection) for char in "\n\r\0"):
                raise ValueError("The game folder's name cannot contain line breaks or null characters.")
            if not selection.exists():
                raise ValueError("The game folder is missing. Use Locate game to reconnect it.")
            return [str(self.launcher)], {**os.environ,
                **({"SANDBOX_DISPLAY_RELAY": "keep-class"} if entry.get("window_class") else {}),
                "NAUTILUS_SCRIPT_SELECTED_FILE_PATHS": str(selection),
                "SANDBOX_BACKEND": str(self.backend),
                "SANDBOX_GAME_NAME": entry["name"]}
        flags = self.flags(entry)
        # Proton's steam.exe (the Steam setting) waits only for a command
        # ending in .exe; anything else it hands to ShellExecute and returns
        # at once, and Proton, then the sandbox, exits with the program barely
        # started. Plain Wine, without that setting, waits for either.
        if installer is not None:
            installer = safe_resolve(installer, strict=True)
            if installer is None or not installer.is_file() \
                    or installer.suffix.lower() not in (".exe", ".msi"):
                raise ValueError("Select a Windows .exe or .msi installer")
            # Installer media stay read-only; all installed files go into this sandbox.
            flags += self.installer_binds(installer)
            target = "/installer/" + installer.name
            command = ["msiexec.exe", "/i", target] if installer.suffix.lower() == ".msi" else [target]
        elif tool:
            if tool not in ("winecfg", "regedit", "cmd"):
                raise ValueError("Unknown Wine tool")
            # cmd would inherit steam.exe's console, which is the launch log
            # with nothing to read; wineconsole gives it a window and waits.
            command = ["wineconsole.exe", "cmd.exe"] if tool == "cmd" else [tool + ".exe"]
        else:
            target = program or entry.get("program", "")
            if not target:
                raise ValueError("Choose the installed game or launcher on the Programs page first")
            self.program_host(entry, target)
            command = [target, *shlex.split(entry.get("arguments", ""))]
        env = {**os.environ, "SANDBOX_DISPLAY_RELAY": "keep-class"} if entry.get("window_class") else None
        return [*flags, "--", entry["directory"], *command], env

    def windows_drive(self, name):
        """The prefix's C: drive, only as a real folder: games can replace any part of the path."""
        path = self.capture(name)
        for part in ("compat", "pfx", "drive_c"):
            path = path / part
            if path.is_symlink():
                raise ValueError("The Windows drive is not a folder in this sandbox")
            if not path.is_dir():
                raise ValueError("This sandbox has no Windows drive yet")
        return path

    @staticmethod
    def upper_hides_parent(upper, relative):
        """Whether an upper-layer entry replaces a folder above RELATIVE, so
        nothing from the lower layer below it is visible."""
        path = upper
        for part in Path(relative).parts[:-1]:
            path = path / part
            if path.is_symlink() or (path.exists() and not path.is_dir()):
                return True
            if not path.exists():
                return False
        return False

    @staticmethod
    def upper_whiteout(upper, relative):
        """Whether the upper layer's whiteout marks hide RELATIVE's lower file.
        fuse-overlayfs writes a .wh.<name> beside a deleted entry and a
        .wh..wh..opq into a folder whose lower contents it hides; either one
        on any component hides the file. The kernel overlay's own whiteouts
        are 0:0 devices on the path itself, which the caller's checks catch."""
        path = upper
        parts = Path(relative).parts
        for part in parts[:-1]:
            if (path / (".wh." + part)).exists() or (path / ".wh..wh..opq").exists():
                return True
            path = path / part
            if not path.exists():
                return False
        return (path / (".wh." + parts[-1])).exists() or (path / ".wh..wh..opq").exists()

    def program_host(self, entry, program):
        """Translate only files actually exposed as this sandbox's game or C: drive."""
        capture = self.capture(entry["name"])
        upper = None
        if program.startswith("/compat/pfx/drive_c/"):
            root = self.windows_drive(entry["name"])
            relative = program[len("/compat/pfx/drive_c/"):]
            candidates = [(root, root / relative)]
        elif program.startswith("/game/"):
            relative = program[len("/game/"):]
            upper = self.upper_layer(entry["name"])
            roots = [upper]
            if entry.get("directory"):
                roots.append(Path(entry["directory"]))
            candidates = [(root, root / relative) for root in roots]
        else:
            raise ValueError("Select a program inside this sandbox")
        if ".." in Path(relative).parts or Path(relative).is_absolute():
            raise ValueError("Select a program inside this sandbox")
        for root, path in candidates:
            try:
                present = path.is_file()
                # A whiteout, a directory or a dangling link hides the lower file.
                hidden = path.exists() or path.is_symlink()
                if upper is not None and root == upper:
                    hidden = hidden or self.upper_hides_parent(upper, relative) \
                        or self.upper_whiteout(upper, relative)
            except OSError:
                # A folder the game made unreadable may be hiding the file.
                break
            resolved = safe_resolve(path)
            root_resolved = safe_resolve(root)
            if present and resolved is not None and root_resolved is not None \
                    and resolved.is_relative_to(root_resolved):
                return path
            if hidden:
                break
        raise ValueError("The selected program no longer exists in this sandbox")

    def programs(self, entry):
        capture = self.capture(entry["name"])
        rw = self.upper_layer(entry["name"])
        roots = [(rw, "/game")]
        if entry.get("directory"):
            roots.insert(0, (Path(entry["directory"]), "/game"))
        try:
            roots.insert(0, (self.windows_drive(entry["name"]), "/compat/pfx/drive_c"))
        except ValueError:
            pass
        found = {}
        for root, prefix in roots:
            if not root.is_dir():
                continue
            if root == rw:
                root_resolved = safe_resolve(root)
                capture_resolved = safe_resolve(capture)
                if root_resolved is None or capture_resolved is None \
                        or not root_resolved.is_relative_to(capture_resolved):
                    continue
            for folder, dirs, files in os.walk(root, followlinks=False):
                dirs[:] = [d for d in dirs if d.lower() not in
                           ("windows", "$recycle.bin", "system volume information")]
                for filename in files:
                    if root == rw and filename.startswith(".wh."):
                        continue  # a whiteout mark, not a program
                    if not filename.lower().endswith(".exe"):
                        continue
                    path = Path(folder) / filename
                    relative = path.relative_to(root).as_posix()
                    target = prefix + "/" + relative
                    try:
                        self.program_host(entry, target)
                    except ValueError:
                        continue
                    found[target] = ("C:\\" + relative.replace("/", "\\")) \
                        if prefix.startswith("/compat") else relative
        return sorted(found.items(), key=lambda pair: (
            bool(re.search(r"unins|crash|redist|setup|install|helper", pair[1], re.I)),
            pair[1].casefold()))

    def sandbox_lock(self, name):
        """sandbox-game's lock for NAME, or None while a launch or delete holds it."""
        self.capture(name)
        path = self.root / ".locks" / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return None
        return fd

    def start(self, entry, **kwargs):
        if entry["name"] in self.running():
            raise ValueError("This sandbox is running. Stop it before starting another program.")
        command, env = self.command(entry, **kwargs)
        try:
            self.refresh_shortcuts(entry, self.icon(entry))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # desktop integration must not prevent a game from starting
        if command == [str(self.launcher)]:
            # The file-manager launcher writes this same log itself.
            return subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, start_new_session=True)
        path = self.log_path(entry["name"])
        # sandbox-game takes this lock itself before creating anything: hold it
        # only for the log, then let go so the launch can take it next.
        lock = self.sandbox_lock(entry["name"])
        if lock is None:
            raise ValueError("This sandbox is running. Stop it before starting another program.")
        log = None
        try:
            with self.lock:
                if not path.parent.is_dir():
                    raise ValueError("This sandbox no longer exists")
                log = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC,
                              0o644)
                os.ftruncate(log, 0)
            os.close(lock)
            lock = None
            return subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        finally:
            if lock is not None:
                os.close(lock)
            if log is not None:
                os.close(log)

    def log_path(self, name):
        return self.capture(name) / "lastrun.log"

    def old_log_path(self, name):
        """Beside the folder, where launches before logs moved into it left them."""
        self.capture(name)
        return self.root / (name + "-lastrun.log")

    def read_log(self, name):
        path = self.log_path(name)
        try:
            if not path.exists():
                path = self.old_log_path(name)
            with path.open("rb") as stream:
                stream.seek(0, 2)
                size = stream.tell()
                stream.seek(max(0, size - 256 * 1024))
                return stream.read().decode("utf-8", errors="replace").replace("\x00", "\ufffd")
        except FileNotFoundError:
            return "No launch log yet."
        except OSError as error:
            return f"Cannot read the launch log: {error}"

    def stats(self, name):
        total = last = 0
        try:
            for line in (self.capture(name) / "playtime").read_text().splitlines():
                start, seconds = map(int, line.split())
                total += seconds
                last = max(last, start + seconds)
        except (OSError, ValueError):
            pass
        return total, last

    def operate(self, name, operation, timeout=None):
        self.capture(name)
        if operation not in ("stop", "delete", "reset-install", "remove-prefix"):
            raise ValueError("Unknown sandbox operation")
        # Removing a large prefix, or a whole sandbox, can outlast a stop.
        if timeout is None:
            timeout = 600 if operation in ("delete", "remove-prefix") else 40
        process = subprocess.Popen([str(self.backend), "--" + operation, name],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, errors="replace",
                                   start_new_session=True)
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # sandbox-game starts its own children; end the whole group too.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            for stream in (process.stdout, process.stderr):
                stream.close()
            raise
        result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        if result.returncode:
            raise ValueError(result.stderr.strip() or result.stdout.strip() or "Operation failed")
        if operation == "delete":
            self.remove_shortcuts(name)
        return result.stdout
