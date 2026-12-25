"""Canonical repository paths for the test suite, and a neutral environment."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SECURITY = SRC / "security"
UI = SRC / "ui"
ENGINES = SRC / "engines"
NWJS = ENGINES / "nwjs"
DESKTOP = ROOT / "desktop"
NAUTILUS = DESKTOP / "nautilus"
KEYS = ROOT / "keys"
SCRIPTS = ROOT / "scripts"

FILES = {
    "sandbox-game": SRC / "sandbox-game",
    "sandbox-attach": SRC / "sandbox-attach",
    "sandbox-get-runtime": SRC / "sandbox-get-runtime",
    "sandbox-game-lib": SRC / "sandbox-game-lib",
    "sandbox-discord-bridge": SRC / "sandbox-discord-bridge",
    "sandbox-landlock": SECURITY / "sandbox-landlock",
    "sandbox-seccomp": SECURITY / "sandbox-seccomp",
    "sandbox-uid": SECURITY / "sandbox-uid",
    "sandbox-manager": UI / "sandbox-manager",
    "sandbox-manager-lib.py": UI / "sandbox-manager-lib.py",
    "sandbox-game-dialog": UI / "sandbox-game-dialog",
    "sandbox-game-icon": UI / "sandbox-game-icon",
    "sandbox-evb-unpack": ENGINES / "sandbox-evb-unpack",
    "sandbox-godot-pack": ENGINES / "sandbox-godot-pack",
    "sandbox-kirikiri-prep": ENGINES / "sandbox-kirikiri-prep",
    "nwjs-casefold.js": NWJS / "nwjs-casefold.js",
    "nwjs-save-slots.js": NWJS / "nwjs-save-slots.js",
    "nwjs-text-hook.js": NWJS / "nwjs-text-hook.js",
    "Sandbox game": NAUTILUS / "Sandbox game",
    "Sandbox game preferences": NAUTILUS / "Sandbox game preferences",
    "Stop sandboxed game": NAUTILUS / "Stop sandboxed game",
    "eu.nosini.SandboxManager.desktop": DESKTOP / "eu.nosini.SandboxManager.desktop",
    "kirikiri-release-ed448.pub": KEYS / "kirikiri-release-ed448.pub",
    "kirikiri-release-mldsa87.pub": KEYS / "kirikiri-release-mldsa87.pub",
    "renpy-release-key.asc": KEYS / "renpy-release-key.asc",
    "get-satellite.sh": SCRIPTS / "get-satellite.sh",
}


# Settings and folders of the user's own, which the tests would hand on to
# what they start. A test that wants one sets it.
SETTINGS = {"XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME",
            "MANGOHUD", "PROTON_DIR", "MKXP_DIR", "KAWARIKI_DIR", "PGMMV_DIR", "NWJS_DIR",
            "RENPY_SDK_DIR", "GODOT_RUNTIME", "KRKRSDL3", "KRKRSDL3_URL",
            "DOTNET_ROOT", "DOTNET_ROOT_X64", "DOTNET_ROOT_ARM64"}


def drop_settings(environ):
    """Take the user's settings out of ENVIRON, all but the tests' own."""
    for key in list(environ):
        if key in SETTINGS or (key.startswith("SANDBOX_") and not key.startswith("SANDBOX_TEST_")):
            del environ[key]


drop_settings(os.environ)


def takes_turns(group):
    """Marks a test or class that shares something of the machine's with the
    others of GROUP: run_parallel.py never runs two of those at once."""
    def mark(item):
        item.takes_turns = group
        return item
    return mark


def repo_path(name):
    """Resolve a repository file by logical name or repo-relative path."""
    return FILES.get(name, ROOT / name)
