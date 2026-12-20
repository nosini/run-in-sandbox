"""Canonical repository paths for the test suite."""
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


def repo_path(name):
    """Resolve a repository file by logical name or repo-relative path."""
    return FILES.get(name, ROOT / name)
