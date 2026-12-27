# Configuration

Every setting can be saved for one game or as the default for all games. The
manager's **Settings** page and the **Sandbox game preferences** script in
Nautilus show the same controls and write the same [files](#preferences-files).
Most settings also have an option of `sandbox-game`, for one launch: see
[Command line](#command-line).

## The preferences window

**Sandbox game preferences** is a single window for the launcher, display,
MangoHud, HDR, network, gamescope resolution and fullscreen, and engine
settings. When a Windows `.exe` is present, **Launch with** offers **Automatic**
and **Proton (Windows .exe)**. Proton skips NW.js, mkxp-z, PGMMV, the Ren'Py SDK
runtime, the Godot Linux runtime, krkrsdl3 and native `.sh` launchers and runs
the Windows executable. This choice is saved per game or as the library-wide
default; choose Automatic for an individual game to override a default that
forces Proton. The Windows executable still gets a picker when several
candidates remain.

Changing the launcher updates the controls in that same window. The display is
one choice, each entry saying what happens: native Wayland; native Wayland in
gamescope; X11 in gamescope (private Xwayland); or the host X server. Only what
the game can do is offered — a Windows game does not get Wayland in gamescope,
which Wine's Wayland driver cannot use, a Ren'Py build without SDL's Wayland
driver gets only the X11 entries, and so does a Godot export for Windows built
before 4.3 when it runs on the official Linux runtime — and a setting it cannot
have opens as what it gets instead. The Proton version and mod loaders are asked
for Windows games only; the NW.js version, whether file names ignore case, what
WebGL runs on, and the save slots and clipboard plugins, for NW.js games only.
Kawariki is asked for mkxp-z games. The .NET runtime and Proton for a program
that starts Wine itself are asked for native programs only; see [Native programs
that need .NET, or run Wine
themselves](engines.md#native-programs-that-need-net-or-run-wine-themselves).
Turning on **Internet** shows the LAN controls, and **Private hosts file** the
hosts entries; see [Network](isolation.md#network). **Folders** lists folders
the game can read, one per line, with **Add folder…** to pick one; see [Folders
a game can read](isolation.md#folders-a-game-can-read). Choosing gamescope shows
resolution and fullscreen controls inline. Split display also offers **Private
X11 backend**: gamescope or satellite. **Main monitor for Wayland windows**, for
Windows games in native Wayland or split display, lists the connected monitors;
see [Choosing the monitor](proton.md#choosing-the-monitor).

**Isolation** chooses what stands between the game and the graphics driver:
**Bubblewrap**, with the GPU used directly (the default); **Bubblewrap with
virtual GPU**; **gVisor with virtual GPU**, for 64-bit games in gamescope; or
**MicroVM with virtual GPU**, which adds **MicroVM memory**
and **MicroVM vCPUs**. See [Virtualized GPU and
MicroVM](advanced-isolation.md#virtualized-gpu-and-microvm). With split display,
the virtual GPU also offers **X11 windows can use the GPU too**; see [Split
display](advanced-isolation.md#split-display).

**Discord activity** is off, detects the game, or also lets the game set its own
presence; **Discord application ID** is for games Discord does not know. See
[Discord activity](usage.md#discord-activity).

Save applies all changes together; Cancel or closing the window leaves the
settings untouched.

Each dropdown (launch with, display, X11 backend, Proton version, NW.js version,
file names, WebGL, Kawariki, Proton for a program that starts Wine itself,
gamescope resolution) starts with **Default — …**, naming the value it stands
for. For a game that is the defaults' value; for the defaults it is the built-in
one. Choosing it removes the setting from the file being saved, so it follows
later changes to the defaults. A dropdown the game's file has no value for
starts on Default; any other choice is saved, even one equal to the defaults.
Each scope keeps its own dropdown choices: switching **Save for** shows the
other scope's settings, and switching back restores the first. A choice left on
Default stays on Default for its own scope, while the defaults show any value
their file already holds. The resolution and fullscreen switch share
`gamescope_args`: with a Default resolution and a fullscreen choice different
from the defaults', the game's file keeps the defaults' resolution too. With the
defaults, **None**, **No override** and the monitor's **Automatic** already are
the built-in values, so those three dropdowns offer no Default. For a game,
**None** and **Automatic** are saved only when the defaults have something else
to turn off, and go back to Default otherwise.

**Sandbox protections** offers **Separate uid backend** (none, a persistent
subordinate uid through `newuidmap`, or a transient systemd uid), **Seccomp
filter** (denylist or allowlist), and **Seccomp mode** (enforce or log only).
These controls are also in the manager's **Settings** page. **Save for** selects
this game or all games' defaults; each scope keeps its own choices. An unset
game choice follows the defaults, then the environment. An unset default uses
the environment. A saved choice always overrides its environment variable,
including when the game is launched from the CLI. Choosing **None** explicitly
turns off a separate uid, even if the environment enables one. Leaving that
choice unset preserves an existing sandbox's remembered uid backend when no
environment variable selects one. Backend changes take effect at the next launch
and keep the sandbox's files; see [A uid of its
own](advanced-isolation.md#a-uid-of-its-own). The unset choice reads **Default —
…** with the value it currently stands for and where that comes from: the
defaults, an environment variable, this sandbox's current uid backend, or the
built-in value. The window resolves variables from its own environment, normally
the desktop's; a game started from a shell with other variables can differ.

**Appearance (all dialogs)** offers **System**, **Light** and **Dark**, with
an immediate preview. Save remembers the choice for preferences, launcher
pickers, error windows and confirmations; Cancel discards the preview.
Appearance is stored separately in `~/.config/sandbox-game/interface` as
`theme=system`, `theme=light` or `theme=dark`, independent of per-game settings
and the **Save for** choice. System follows the desktop's light/dark preference.

## Preferences files

```
~/.config/sandbox-game/games/<name>   per game — wins
~/.config/sandbox-game/defaults       library-wide fallback
```

Plain `key=value`, read rather than sourced, and meant to be edited by hand:

```ini
wayland=0|1
wayland_x11=0|1
x11_backend=gamescope|satellite
x11_exe=Launcher.exe
mangohud=0|1
hdr=0|1
isolation=bwrap|vtest|gvisor|microvm
vm_memory=
vm_cpus=
virtual_gpu=0|1   # legacy alias for isolation=bwrap|vtest
gpu_dri3=0|1
net=0|1
mod_loaders=0|1
steam=0|1
hide_tray=0|1
gamescope_frames=0|1
launch_with=auto|proton
nwjs=auto|<version>
casefold=0|1
webgl=auto|vulkan
save_slots=0|1
text_hook=0|1
kawariki=0|1
gamescope=0|1
host_x11=0|1
gamescope_args=-f -W 2560 -H 1440
env=SOME_VARIABLE=value SOME_OTHER=value
primary_monitor=|DP-1
proton=auto|<install name>
dotnet=0|1
with_proton=|auto|<install name>
lan=0|1
mac_vendor=0|1
lan_allow=10.0.50.105:443, 192.168.1.0/24
lan_block=203.0.113.7
private_hosts=0|1
ro_folders=/mnt/Games/Library:/home/user/Downloads/Games
hosts=10.0.50.105 lobby.example.com login.example.com, 255.255.221.21 telemetry.example.com
hosts_writable=0|1
discord=off|detect|full
discord_app_id=|<17 to 20 digits>
require=landlock,scoped,private-display,limits,audio,seccomp,offline,pasta-domain,allowlist,separate-uid,virtual-gpu,microvm
separate_uid=0|1|systemd
seccomp_policy=denylist|allowlist
seccomp=enforce|log
```

A key left out of a game's file comes from `defaults`; a key there with
nothing after it is a value of its own, the empty one — `gamescope_args=` is
how a game turns off the defaults' fullscreen or resolution, and what the
dialog writes when that is the answer.

The key is the sandbox name, so preferences and captured writes stay in step.
Two games whose folders have the same name share a sandbox; give one of them
`--name`, or an entry in `NAME_MAP` at the top of `src/sandbox-game-lib`, to
separate them.

`host_x11=1` opts into the host X server and overrides the Wayland/gamescope
choices. `gamescope=0` means automatic: X11 games still use a private gamescope
instance unless `host_x11=1`. Resolution and fullscreen are shown inline; anything
else in `gamescope_args`, and all of `env`, is set by hand and carried through
saves untouched. `env` values cannot contain spaces — the list is split on
them.

`wayland_x11=1` with `wayland=1` selects split display for Windows games;
`gamescope` does not matter then. `x11_backend=gamescope` (the default) uses
`gamescope_args`; `x11_backend=satellite` keeps those arguments but ignores
them. Other engines run such a setting as plain native Wayland. `wayland_x11` is
read from the same file as the rest of the display choice: a game's own file
that sets `wayland`, `gamescope` or `host_x11` without it does not get split
display from the defaults. `x11_exe` is optional and only applies to that mode.
An empty value uses the runner's own built-in selection; names and path
fragments may contain spaces.

`env` explicitly adds variables to the clean sandbox environment, including
when launching from the file manager.

`primary_monitor` is a connector name, or empty for the runner's own choice, and
applies only to Windows games with `wayland=1`, and there not to split display's
X11 windows. It sets `WAYLANDDRV_PRIMARY_MONITOR` and wins over the same variable
in `env`.

`hdr` does nothing with `host_x11=1`. `isolation=vtest` (or legacy
`virtual_gpu=1`), `isolation=gvisor` and `isolation=microvm` do not start with
`host_x11=1`; `isolation=gvisor` also refuses `wayland_x11=1`, and `wayland=1` unless the
game gets X11 in gamescope anyway, as Windows games do with `gamescope=1`;
`isolation=microvm` also refuses `wayland_x11=1`, `hosts_writable=1` and
`separate_uid=1|systemd`. `vm_memory` (e.g. `16G`, `8192M`) and `vm_cpus`
(`1..255`) apply only when `isolation=microvm`; empty values use the defaults
(half of host RAM, logical CPUs minus 2). `gpu_dri3` applies only with
`isolation=vtest` and split display, and overrides `SANDBOX_GPU_DRI3` the way
the protection settings below override theirs; unset, the window's **Default**
names the value that applies. See [Virtualized
GPU](advanced-isolation.md#virtualized-gpu),
[gVisor](advanced-isolation.md#gvisor) and
[MicroVM](advanced-isolation.md#microvm). `dotnet` applies only to a native
program recognised as needing a .NET runtime. `with_proton` applies only when
the game runs natively; empty means none. It mounts the runner at `/proton` and
sets `WINEDLLPATH` so Wine can find the runner's separate DLLs. Point the native
launcher at `/proton/files/bin/wine`. When switching an existing prefix from
another Wine, run that binary with `wineboot -u` and `WINEPREFIX` set to the
launcher's prefix before starting the Windows game. This refreshes the prefix's
builtin DLLs, including dependencies needed by Direct3D; the native launcher
manages its own prefix. `nwjs` applies only to RPG Maker MV/MZ and names a found
build by the version in its directory name; `auto` is the newest, and `NWJS_DIR`
overrides it. `save_slots` and `text_hook` apply only to RPG Maker MV/MZ games
and default to `0`; see [Save slots and copying
dialogue](engines.md#save-slots-and-copying-dialogue). `kawariki` applies only
under mkxp-z; it defaults to `1` and does nothing when Kawariki is not
installed. `lan` and `lan_allow` apply only with `net=1`. `lan_block`, set
by hand, names [further addresses to refuse](isolation.md#refusing-more-addresses)
to every launch with internet, one from the command line included. `hosts` and
`hosts_writable` apply only with `private_hosts=1`; commas separate the entries
in `hosts`. `ro_folders` lists [folders the game can
read](isolation.md#folders-a-game-can-read), separated by colons as in `PATH`; a
folder whose path has a colon in it, or whose name ends with a space, cannot be
listed. A game without a list of its own gets the defaults' list, and the
preferences show which folders that is; a list of its own replaces it. As with
`env`, an empty `ro_folders=` written by hand in a game's file gives it none.
`discord` is `off`, `detect` or `full`, and a missing key means `off`; see
[Discord activity](usage.md#discord-activity). `discord_app_id` is 17 to 20
digits or empty, and only matters with `detect` or `full`: empty means the game
is matched against the list of detectable games instead. `require` lists the
[required protections](isolation.md#required-protections), separated by commas;
`all` means the first six, up to `seccomp`, and an empty value none. `separate_uid`, `seccomp_policy`
and `seccomp` override `SANDBOX_SEPARATE_UID`, `SANDBOX_SECCOMP_POLICY` and
`SANDBOX_SECCOMP`, respectively: per-game settings win over defaults, which win
over the environment. Unset controls remove the key from the selected scope,
restoring inheritance. A hand-written empty value uses the environment directly.
Without a uid choice in either preferences or the environment, an existing
capture keeps its previous backend. With no seccomp choices, the filter is an
enforced denylist. Log only allows the blocked calls through and cannot satisfy
`require=seccomp` or `require=allowlist`.

## Command line

```sh
sandbox-game [--wayland] [--name NAME] [--mangohud] [--gamescope[=ARGS]]
             [--wayland-x11 [--x11-backend=gamescope|satellite] [--x11-exe EXE]]
             [--host-x11|--headless] [--hdr] [--env K=V] [--ro SRC DST] [--ro-folder DIR]
             [--virtual-gpu|--gvisor|--microvm [--vm-memory SIZE] [--vm-cpus N]]
             [--discord MODE] [--discord-app-id ID]
             [--dotnet[=DIR]] [--with-proton[=VER]] [--net [--allow-lan LIST|--lan] [--mac-vendor]]
             [--hosts] [--add-host "ADDR NAME..."] [--hosts-writable]
             [--nwjs-version=VER] [--require LIST]
             [--proton[=VER] [--mod-loaders] [--steam] [--hide-tray] [--gamescope-frames]
              |--mkxp[=DIR]|--pgmmv[=DIR]|--renpy[=SDK]|--godot[=RUNTIME]
              |--kiri[=RUNTIME]]
             GAMEDIR CMD...
sandbox-game --stop NAME | --stop-all
sandbox-game --list | --reset-install NAME | --remove-prefix NAME | --delete NAME
sandbox-game --check | --print-name GAMEDIR | --list-proton | --list-nwjs
```

`sandbox-game --help` lists the options. With bash-completion, Tab completes
them too, along with running sandboxes after `--stop`, Proton installs after
`--proton=`, NW.js versions after `--nwjs-version=`, and the command: type
`/game/` and it lists the game's folder, as the sandbox will see it.

`CMD` refers to the game at `/game`, not at its path on disk:

```sh
sandbox-game ~/Games/SomeRenpyGame /game/SomeRenpyGame.sh
sandbox-game --proton ~/Games/SomeWindowsGame /game/game.exe
sandbox-game --proton=GE-Proton11 ~/Games/Foo /game/bin/foo.exe -windowed
sandbox-game --mkxp ~/Games/SomeVXAceGame          # CMD omitted: the runtime is the program
sandbox-game --pgmmv ~/Games/SomePixelGameMakerGame
sandbox-game --renpy ~/Games/SomeWindowsOnlyRenpyGame   # the Linux runtime of its Ren'Py SDK
sandbox-game --godot ~/Games/SomeWindowsOnlyGodotGame   # the official runtime of its version
sandbox-game --gamescope='-f -W 2560 -H 1440' --mangohud ~/Games/Unity /game/game.x86_64
```

| Option | |
|---|---|
| `--wayland` | native Wayland instead of Xwayland. With `--proton` this selects winewayland. |
| `--wayland-x11` | Proton's native Wayland game with private X11 for compatible launchers/helpers |
| `--x11-backend=gamescope\|satellite` | with `--wayland-x11`: choose the private X11 backend; gamescope is the default |
| `--x11-exe EXE` | with `--wayland-x11`: an extra executable name or Windows path fragment for the runner's X11 selection |
| `--name NAME` | override the sandbox name, otherwise derived from the folder |
| `--net` | internet access, and only that; see [Network](isolation.md#network) |
| `--allow-lan LIST` | with `--net`: these LAN addresses or networks after all, optionally only one port or protocol; see [Network](isolation.md#network) |
| `--lan` | with `--net`: the whole LAN, but still not this machine |
| `--mac-vendor` | with `--net`: a network card address that starts like the host card's; see [Machine identifiers](isolation.md#machine-identifiers) |
| `--hosts` | a private `/etc/hosts`; see [Private hosts file](isolation.md#private-hosts-file) |
| `--add-host "ADDR NAME..."` | an entry in it, ahead of the host's own; implies `--hosts`, repeatable |
| `--hosts-writable` | the game may edit that file too; it is then kept in the capture folder |
| `--dotnet[=DIR]` | the host's .NET runtime, read-only at `/dotnet` |
| `--with-proton[=VER]` | a Proton install, read-only at `/proton`, for a native program that starts Wine itself |
| `--host-x11` | use the host X server; permits observing/controlling other X clients, mutually exclusive with `--wayland` and `--gamescope` |
| `--headless` | no display sockets, compositor or GPU devices; mutually exclusive with display flags |
| `--mangohud` | the MangoHud overlay. Exporting `MANGOHUD=1` opts in identically. |
| `--hdr` | HDR for games that offer it; see [HDR](display.md#hdr) |
| `--virtual-gpu` | Vulkan through a render server of the launch's own, keeping GPU device nodes out of the game's reach; see [Virtualized GPU](advanced-isolation.md#virtualized-gpu) |
| `--gvisor` | `--virtual-gpu`, with the game under gVisor, which answers its system calls in place of the host's kernel; 64-bit games only, built by `./install.sh --gvisor`; see [gVisor](advanced-isolation.md#gvisor) |
| `--microvm` | run inside a KVM microVM (`libkrun`) with `virtio-gpu` Venus; see [MicroVM](advanced-isolation.md#microvm) |
| `--vm-memory SIZE` | with `--microvm`: guest RAM size (e.g. `16G`, `8192M`; default: half of host RAM) |
| `--vm-cpus N` | with `--microvm`: guest vCPU count (`1..255`; default: host CPUs minus 2) |
| `--gamescope[=ARGS]` | run inside gamescope's nested compositor (default for X11 games); `ARGS` is word-split, so quote the lot |
| `--proton[=VER]` | run `CMD` as a Windows program; the sandbox cwd becomes the `.exe`'s own directory, since games routinely load assets relative to it |
| `--mod-loaders` | with `--proton`: load the mod loader a game ships, such as BepInEx; see [Mod loaders](proton.md#mod-loaders) |
| `--steam` | with `--proton`: start the program through Proton's `steam.exe`, as Steam does, instead of as a non-Steam program; see [Games that expect Steam](proton.md#games-that-expect-steam) |
| `--hide-tray` | with `--proton`: keep closed the window Wine shows tray icons in; see [Tray icons and menu bars](proton.md#tray-icons-and-menu-bars) |
| `--gamescope-frames` | with `--proton`: keep windows' menu bars under gamescope, which Proton otherwise removes; see [Tray icons and menu bars](proton.md#tray-icons-and-menu-bars) |
| `--mkxp[=DIR]` | run an RGSS game natively under mkxp-z; Kawariki is used when installed and `kawariki=1` |
| `--nwjs-version=VER` | the NW.js build for an RPG Maker MV/MZ game, by the version in its directory name; `NWJS_DIR` still wins |
| `--pgmmv[=DIR]` | run a Pixel Game Maker MV game natively; `CMD` is optional and supplies extra player arguments |
| `--renpy[=SDK]` | run a Ren'Py game released for Windows only natively, on the Linux runtime of the Ren'Py SDK of its version; `CMD` is optional and supplies arguments for the game; see [Ren'Py games released for Windows only](engines.md#renpy-games-released-for-windows-only) |
| `--godot[=RUNTIME]` | run a Godot game exported for Windows natively, on the official Linux runtime of its exact version; `RUNTIME` is a runtime file or a template folder, and `CMD` is optional and supplies arguments for the game; see [Godot games exported for Windows only](engines.md#godot-games-exported-for-windows-only) |
| `--kiri[=RUNTIME]` | run a KiriKiri game natively on krkrsdl3; `CMD` is optional; see [KiriKiri](engines.md#kirikiri) |
| `--env K=V` | set a variable inside the sandbox; repeatable, applied last so it wins |
| `--ro SRC DST` | bind something else in read-only |
| `--ro-folder DIR` | let the game read `DIR`, read-only, at the same path; repeatable; see [Folders a game can read](isolation.md#folders-a-game-can-read) |
| `--discord MODE` | show the game in Discord while it runs: `off`, `detect` or `full`; see [Discord activity](usage.md#discord-activity) |
| `--discord-app-id ID` | with `--discord detect` or `--discord full`: a Discord application ID of 17 to 20 digits, for a game Discord does not know; see [Discord activity](usage.md#discord-activity) |
| `--require LIST` | refuse to start unless these protections hold; see [Required protections](isolation.md#required-protections) |
| `--print-name` | print the sandbox name for a directory and exit |
| `--list-proton` | list the Proton installs found, newest first |
| `--list-nwjs` | list the NW.js builds found, newest first |
| `--check` | which protections and features work on this machine, one line each: seccomp and its socket-family filter (`seccomp`), the lock that keeps a sandbox to one launch (`flock`), the sandbox itself (`sandbox`), Landlock (`landlock`), memory, CPU and task limits (`limits`), playback-only sound (`sound`) and the PipeWire version it depends on (`pipewire`), GPU render nodes (`gpu`), `--virtual-gpu` (`venus`), `--gvisor` (`gvisor`), `--microvm` (`microvm`), gamescope (`gamescope`), the desktop's Wayland security context (`wayland`), the satellite X11 backend (`satellite`), `--net` (`network`) and the SELinux domain of its `pasta` (`pasta-domain`), NTSYNC (`ntsync`), and the 32-bit libraries Proton needs (`32-bit`). Then come the required protections of the defaults and of each game (`require`), and any invalid saved settings (`preferences`). `!!` marks something a sandbox here goes without (exit status 1), `--` something optional or not available by design |
| `--stop NAME` | end a running sandbox and everything in it (the game, Wine, anything attached); for a game that hangs or holds on to the screen. Names as `sandbox-attach --list` shows them. The launch it ends exits cleanly, so no failure dialog. |
| `--stop-all` | the same, for every running sandbox |
| `--list` | every sandbox: size, time played, when last played, whether running |
| `--reset-install NAME` | discard what the game changed in its install folder; see [Resetting the install](usage.md#resetting-the-install) |
| `--remove-prefix NAME` | remove the Windows prefix a game that now runs natively left behind; Godot and Ren'Py saves from it move to where the game now looks, other files games left in it, and the registry when games keep settings there, are kept in `prefix-userdata/`; see [Removing a Windows prefix](usage.md#removing-a-windows-prefix) |
| `--delete NAME` | delete a sandbox, saves and all |

`sandbox-attach`, for running programs inside a sandbox, is described under
[Attaching to a running game](usage.md#attaching-to-a-running-game).
