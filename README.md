# run-in-sandbox

Install and manage games in a desktop library, and run each one in a sandbox of
its own. Games can also be started from the file manager or the shell.

Games from itch.io, a jam page or a random archive normally run as the desktop
user, with that user's whole home folder and network in reach. In here, a game
gets:

- **No network**, unless it is allowed the internet. Even then it reaches neither
  the LAN nor services on this machine, and nothing can connect to it.
- **No access to the home folder.** It sees an empty one of its own.
- **No way to change its install.** What it writes goes into a separate folder.
- **One folder for everything it keeps.** `~/game-sandboxes/<name>/` holds the
  saves, settings and Wine prefix. Deleting it makes the game factory-fresh.
- **Less of the kernel and desktop to attack.** A seccomp filter, Landlock, no
  nested user namespaces, a private display, and limits on memory, CPU and tasks.

This is not a complete security boundary against actively malicious software: the
host kernel, graphics drivers and exposed display services remain shared.
[Isolation](docs/isolation.md) describes what a game can and cannot reach.

**Sound needs one more step.** By default games use the desktop's own sound
server, and with it can **record the microphone** and load sound server modules,
some of which reach the network. Installing with
[`--restrict-audio`](docs/installation.md#optional-system-changes) makes sound
playback only; see [Sound](docs/isolation.md#sound).

## Supported games

The engine is recognised from the game's files.

| Game | Runs on |
|---|---|
| Windows programs | [Proton](docs/proton.md) |
| RPG Maker MV/MZ and other NW.js games | [NW.js for Linux](docs/engines.md#rpg-maker-mvmz-and-other-nwjs-games) |
| RPG Maker XP/VX/VX Ace | [mkxp-z](docs/engines.md#rpg-maker-xpvxvx-ace) |
| Pixel Game Maker MV | [its Linux player](docs/engines.md#pixel-game-maker-mv--action-game-maker-mv) |
| Ren'Py, released for Windows only | [the Linux runtime of the Ren'Py SDK](docs/engines.md#renpy-games-released-for-windows-only) |
| Godot, exported for Windows only | [Godot's official Linux runtime](docs/engines.md#godot-games-exported-for-windows-only) |
| KiriKiri visual novels | [krkrsdl3](docs/engines.md#kirikiri) |
| Native Linux games, including AppImages | directly |

These runtimes are installed separately. Sandbox Manager downloads the ones for
Ren'Py, Godot and KiriKiri under **Engines…**, as `sandbox-get-runtime` does from
the shell; the linked pages say where to get the others.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/nosini/run-in-sandbox/main/install.sh | bash
```

This installs the current `main` for the current user, without root and only
under `~/.local`. Running it again updates in place. To read the script first:

```sh
curl -fsSLO https://raw.githubusercontent.com/nosini/run-in-sandbox/main/install.sh
less install.sh && bash install.sh
```

The installer warns about missing dependencies. The main ones are:

- bubblewrap 0.8 or later (not setuid), bash, Python 3 and libseccomp
- gamescope and a Wayland session, for the default display
- GTK 4, libadwaita and PyGObject, for the desktop app
- `pasta`, from the `passt` package, for games that are allowed the internet

[Installation](docs/installation.md) has the full list with package names, and
covers uninstalling, installing a particular version, and the optional SELinux
and audio setup. `sandbox-game --check` shows which protections work on the
machine.

## Use

Open **Sandbox Manager** from the applications menu. **Add game** adds an
unpacked game or runs a Windows installer in a new sandbox. **Play** starts the
selected game, and its page has the settings, logs and saves. See [Sandbox
Manager](docs/usage.md#sandbox-manager).

In Nautilus, right-click a game's folder or launcher and choose **Scripts →
Sandbox game**. **Sandbox game preferences** and **Stop sandboxed game** are in the
same menu.

From the shell, the game's folder appears at `/game`:

```sh
sandbox-game ~/Games/SomeGame /game/SomeGame.sh
sandbox-game --proton ~/Games/SomeWindowsGame /game/game.exe
sandbox-game --net --proton ~/Games/SomeOnlineGame /game/game.exe
sandbox-game --list
sandbox-game --stop SomeGame
```

## Documentation

- [Installation](docs/installation.md): dependencies, optional system changes,
  uninstalling
- [Everyday use](docs/usage.md): Sandbox Manager, where saves are, attaching Cheat
  Engine or a shell, Discord activity
- [Configuration](docs/configuration.md): every setting, preferences file key and
  command line option
- [Windows games](docs/proton.md): Proton, launchers, mod loaders, video
- [Other engines](docs/engines.md): installing and using each runtime
- [Display](docs/display.md): display modes, HDR, taskbar icons, known problems
- [Isolation](docs/isolation.md): what a game can reach, network, sound, and
  requiring protections per game
- [Stronger isolation](docs/advanced-isolation.md): a uid of its own for each game,
  the virtualized GPU, gVisor and the microVM

[Development](docs/development.md) covers running the tests and how the pieces
behave.

## License

[AGPL-3.0-or-later](LICENSE).

The optional `sandbox-xwayland-satellite` helper installed via [the private
satellite build](docs/display.md#private-satellite-build) is licensed separately
under MPL-2.0 (`scripts/get-satellite.sh` places its license text alongside the
binary as `satellite-LICENSE`). The games this runs are neither part of nor
covered by either.
