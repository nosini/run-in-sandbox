# run-in-sandbox

Install and manage games in a desktop library, and run them in a bwrap sandbox.
They can also be launched from the file manager or the shell.

Games from itch.io, a jam page, or a random archive are unpacked and run as the
desktop user, with that user's whole home directory in reach. This puts one
between them and the user:

- **No network.** `--unshare-all` takes the net namespace with it. A game that
  needs the internet can be given it, and only it: never the LAN, never a
  service on this machine, never an incoming connection.
- **No `$HOME`.** The real one is not bound at all; a fresh, empty one is
  redirected into the capture directory.
- **No writes to the install.** The game directory is presented at `/game` as an
  overlay, so the copy on disk is never modified and every write is captured.
- **Everything in one folder.** `~/game-sandboxes/<name>/` holds the saves, the
  configs, the Wine prefix — delete it and the game is factory-fresh.
- **Less kernel to aim at.** No nested user namespaces, a seccomp filter
  over the syscalls and socket types a game never needs, only the GPU's
  render nodes, Landlock holding the game to its mounts, and memory, CPU and
  task limits, so a runaway game cannot take the desktop with it.

The default display uses gamescope's private Xwayland, the device filesystem is
private, and the game's environment starts from an allowlist. Audio is always
on — too many games refuse to start without a sound device to withhold it — and
by default goes through the host's own PipeWire and Pulse sockets. That
includes **microphone and monitor recording, and loading sound server
modules**, some of which reach the network. `./install.sh --restrict-audio`
makes it playback only; see [Sound](#sound).
`--host-x11` explicitly grants access to other host X applications; do not
enable it for an untrusted game.

This is not a complete security boundary against actively malicious software.
The host kernel, graphics drivers and exposed display services remain shared.

Five engines are handled without being told which is which: RPG Maker MV/MZ
and other NW.js games, Ren'Py and other native `.sh` games, RPG Maker XP/VX/VX Ace (natively,
via mkxp-z — no Wine), Pixel Game Maker MV (natively, including encrypted
games), and Windows `.exe` games via Proton. Ren'Py games released for Windows
only run natively too, once the Ren'Py SDK of their version is unpacked, and
so do Godot games exported for Windows only, once the official Linux runtime
of their exact version is installed, and KiriKiri visual novels once the
krkrsdl3 engine is. `sandbox-get-runtime` downloads each of these.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/nosini/run-in-sandbox/main/install.sh | bash
```

That downloads the current `main` and installs it for the current user; no root, and
nothing outside `~/.local`. From a checkout, `./install.sh` installs that
checkout instead. Either way, running it again updates in place, and it warns
about anything missing from the [dependencies](#dependencies) below.

Piping a script from the internet into a shell runs whatever the server sends.
To read it first:

```sh
curl -fsSLO https://raw.githubusercontent.com/nosini/run-in-sandbox/main/install.sh
less install.sh && bash install.sh
```

`REF=<branch or tag>` installs something other than `main`
(`curl ... | REF=<tag> bash`). Root installs from a pipe download only an
immutable source: `REF` must name a full commit hash or a release tag such as
`v1.2.3`, not a branch. The administrator commands below run from a checkout,
which needs no download. To remove the
scripts again, `./install.sh --uninstall`, or through the pipe
`... | bash -s -- --uninstall`. That leaves `~/game-sandboxes` (saves and Wine
prefixes), the preferences and the shared tools folder alone. The per-user
install, `--restrict-audio` and `--uninstall` refuse to run as root; the
explicit administrator modes are the only ones for `sudo`.

`./install.sh --restrict-audio` (or `... | bash -s -- --restrict-audio`)
additionally makes games' sound playback only; see [Sound](#sound). It changes
the user's sound setup, so it is not done unless asked, and once done every later
install keeps it current. `--uninstall` takes it out again.

On SELinux systems, `sudo ./install.sh --selinux` also loads a policy module that
confines the `pasta` behind `--net`; see [Network](#network).

What goes where:

| File | Installed to |
|---|---|
| `sandbox-manager`, `sandbox-game`, `sandbox-attach`, `sandbox-get-runtime` | `~/.local/bin/` |
| `sandbox-seccomp`, `sandbox-landlock`, `sandbox-game-lib`, `nwjs-casefold.js`, `nwjs-save-slots.js`, `nwjs-text-hook.js`, `sandbox-evb-unpack` and `sandbox-godot-pack` (mode 644) | `~/.local/lib/sandbox-game/` |
| `sandbox-game-dialog`, `sandbox-game-icon` | `~/.local/lib/sandbox-game/` |
| `sandbox-manager-lib.py` | `~/.local/lib/sandbox-game/` |
| `eu.nosini.SandboxManager.desktop` | `~/.local/share/applications/` |
| `Sandbox game`, `Sandbox game preferences`, `Stop sandboxed game` | `~/.local/share/nautilus/scripts/` |
| (empty) shared tools folder | `~/.local/share/sandbox-game/tools/` |
| `completions/sandbox-game`, `completions/sandbox-attach` | `~/.local/share/bash-completion/completions/` |

The helpers are nothing to run by hand, so they stay off `PATH`, in the place
for a program's private files. `sandbox-game-lib` holds the parts the launcher,
the preferences dialog and `sandbox-game` must agree on; it is kept out of the
scripts directory, where Nautilus would list it as a menu entry of its own.
`nwjs-casefold.js` goes into RPG Maker MV/MZ games, as do `nwjs-save-slots.js`
and `nwjs-text-hook.js` when the preferences ask for them, and
`sandbox-evb-unpack` unpacks NW.js games that come packed into their `.exe` or
a `package.nw` (see below).
`sandbox-godot-pack` reads a Godot Windows export's pack header and directory.
Each of them is looked for in the checkout first, so a checkout
runs as it is, then there, then on `PATH`. An earlier install kept them in
`~/.local/bin/`; `install.sh` clears those copies out.

Open **Sandbox Manager** from the applications menu, or run `sandbox-manager`.
Games can also be started by right-clicking a game folder in Nautilus → **Scripts** → **Sandbox game**.

## Manage the library

The manager lists the sandboxes in a searchable sidebar. Select a game to
launch or stop it, view its log and playtime, open its files, or change its
settings. Closing the manager leaves running games open.

The filter below search switches between **All games**, **Installed in sandbox**,
and **External game folder**. The location of the game's files determines the
category, independently of which runtime it uses. Older entries with an unknown
location remain visible under **All games** until their folder is located.

Under each title the list shows what Play starts the game with, as
**Overview → Runs with** does: RPG Maker MV/MZ on NW.js, RPG Maker
XP/VX/VX Ace on mkxp-z, Pixel Game Maker MV on its Linux player, Ren'Py's
own Linux build, a Godot game on its official Linux runtime, another Linux
program, or a Windows program under Proton,
which **Launch with Proton** in the settings also chooses. The search matches
this text as well as the title, so `mkxp` or `VX Ace` lists the games mkxp-z
runs, `renpy` the Ren'Py games, and `godot` the Godot games. It names the engine family,
the same one the launcher goes by: the launcher does not tell XP, VX and
VX Ace apart, nor MV and MZ. A game added by an older version has its engine
detected once its folder is found, and keeps it.

The manager caches engine detection in each sandbox's `detect.json`. Changes
to the selected file, the top level of the game folder, or installed runtimes
can trigger a new check. When four or more games need checking, the manager
splits the work among four workers. After changes deeper in a game folder,
**Refresh library** clears the detection cache and the folder index. To see
how long each step takes, close the manager and start it from a terminal with
`SANDBOX_MANAGER_TIMING=1 sandbox-manager`.

Game icons are picked up from the selected executable's embedded icon or nearby
PNG/ICO files. Extraction and image decoding run in a separate bwrap sandbox,
and the manager caches a small PNG. No icon searches or downloads are made.
If no suitable icon is found, the library uses its default game icon.

To give a game a readable title, edit **Overview → Display name** and choose
**Save game details**. This updates its name in the library and window while
keeping the existing sandbox folder, settings and saves in place.

To start a game without opening the manager, use **Overview → Shortcuts**.
**Show in the applications menu** adds it to the desktop's app list, and
**Place a shortcut on the desktop** puts a launcher in the desktop folder
(GNOME shows desktop icons only with an extension such as Desktop Icons NG).
A shortcut starts the game as **Play** does, with the game's icon and display
name, and both follow later changes the manager makes. Deleting the sandbox
in the manager removes its shortcuts. Each is a `sandbox-game-NAME.desktop`
file in `~/.local/share/applications` or the desktop folder, running
`sandbox-manager --launch NAME`, which also works from a shell. The manager also
maintains a hidden taskbar entry for every game without an applications-menu
shortcut, in that shortcut's place: `~/.local/share/applications/sandbox-game-NAME.desktop`
with `NoDisplay=true` and `X-RunInSandbox-Hidden=true`. They are
created as the library loads and before Play starts the game, follow name and
icon changes, and are removed when the sandbox is deleted in the manager.
They do not appear in the applications menu or on the desktop. Enabling an
applications-menu shortcut replaces the hidden entry; disabling it restores one.
(Older versions kept them in `~/.local/share/applications/run-in-sandbox/taskbar/`;
the manager moves them as it refreshes the library.)
On KDE Plasma, whose compositor names every window of a sandbox after its
Wayland security context (see [Managing sandboxes](#managing-sandboxes)), the
taskbar matches all of a game's windows, gamescope's included, to its
`sandbox-game-NAME.desktop` entry, visible or hidden, and shows the game's
icon and name. GNOME does the same with a Mutter patched for security contexts
that takes the app ID of `sandbox-game`'s contexts: it looks the app ID up as a
desktop file ID, which is why the entries sit directly in `applications/`.

On stock GNOME, window matching depends on how the game draws its windows.

- For direct native Wayland and host X11 games, `sandbox-display` gives
  each standard Wayland window (`xdg_toplevel`) the app ID
  `sandbox-game-NAME` and each top-level X11 window owned by the sandbox
  the `WM_CLASS` `sandbox-game-NAME`. Under `--host-x11`, it also drops
  `WM_CLIENT_MACHINE` on owned windows so `--hostname localhost` does not
  cause GNOME to treat them as remote and skip app matching. This works
  when a game supplies no ID or changes it later; other host X11 clients'
  windows are left untouched. The relay runs inside the sandbox and passes
  protocol messages and file descriptors between the game and the display
  server. It adds a process and can increase latency. For `--wayland`,
  desktops that provide a security context and games using the dedicated
  SDL or NW.js runners skip it by default; for `--host-x11`, it runs by
  default for those runners too so `WM_CLIENT_MACHINE` is stripped.
- Native SDL games running directly on the desktop with `--wayland` or
  `--host-x11` get the app ID or window class `sandbox-game-NAME`. The
  launcher sets `SDL_APP_ID` for SDL 3 and `SDL_VIDEO_WAYLAND_WMCLASS` or
  `SDL_VIDEO_X11_WMCLASS` for SDL 2. A game can ignore these hints, and
  explicit `--env` values take precedence.
- For NW.js games launched directly on Wayland or host X11, the manager
  and file manager pass `--class=sandbox-game-NAME` to Chromium. The game
  keeps its existing profile and save locations.
- For Proton windows drawn directly on the desktop,
  `StartupWMClass=steam_app_NAME` matches the ID set by compatible Wine
  builds (see [Windows games — Proton](#windows-games--proton)).
- In Proton split display mode (`--wayland-x11 --x11-backend=satellite`),
  the [private satellite helper](docs/satellite.md) gives X11 windows the
  app ID `sandbox-game-NAME`. Upstream satellite forwards each window's
  X11 class instead.
- Gamescope's Wayland backend normally uses the same app ID, `gamescope`,
  for every game. When a C compiler and libc headers are available,
  `./install.sh` builds an optional helper, `gamescope-app-id.so`. The
  launcher preloads it into gamescope (including under `--microvm`) to
  replace that ID with `sandbox-game-NAME` when gamescope calls libdecor,
  and clears its preload before gamescope starts any child processes.
  Gamescope keeps its usual ID without the helper or with builds that
  bypass libdecor. Under `--microvm` it also does so when gamescope has
  file capabilities, such as `cap_sys_nice`, or when the helper's path
  contains a space, a colon or a dollar sign.
- For `--microvm --wayland` (without gamescope) on desktops without
  Wayland security contexts, `sandbox-vm-supervisor` runs
  `sandbox-display` inside the confined VMM domain to give every guest
  window (Wayland and Xwayland, including Proton) the app ID
  `sandbox-game-NAME`.

To disable the relay for a game, add `SANDBOX_DISPLAY_RELAY=0` to its
environment in **Settings**. Set it to `1` to force the relay even on a
desktop with Wayland security contexts or for an SDL runner. The CLI
accepts `--wayland --env SANDBOX_DISPLAY_RELAY=1` or
`--host-x11 --env SANDBOX_DISPLAY_RELAY=0`. Explicit display or SDL ID
overrides take precedence. The relay never runs for non-microVM Proton,
gamescope, headless launches, or TCP X11 `DISPLAY` addresses.

For other games with a missing or incorrect icon, open **Overview → Game
details → Taskbar window class**. Enter the exact Wayland app ID or X11
window class and choose **Save game details**, then relaunch the game.
On GNOME, press **Alt+F2**, enter `lg`, and check the game's class in
**Windows**. This setting writes `StartupWMClass` to the desktop entry.
It can group other copies of the game under the same icon, including
unsandboxed copies. Avoid shared classes such as `gamescope`. Clear the
field to restore automatic matching. When this field is filled in, the
manager skips app-ID and `WM_CLASS` rewriting, the SDL hints and the
NW.js class while keeping host X11 `WM_CLIENT_MACHINE` stripping active
so GNOME still matches the window. A game in gamescope does not need the
field: the desktop sees only gamescope's window, which is named
`sandbox-game-NAME` whatever the field says, as long as the helper
described above is installed.

Visible shortcuts can be edited by hand. The manager updates the name,
`Exec`, `TryExec`, and the icon unless another icon was chosen. It updates
the window class set through Game details and preserves a class edited
by hand.

Choose **Add game → Add an existing game** for an unpacked game. Select its
folder or launcher; its original files stay in place, and saves and changes
are captured in its sandbox. Games launched through the file manager or CLI
also appear in the library. For sandboxes created before the manager recorded
game locations, **Locate game** reconnects the original folder to its saves.
Native Linux exports, including Godot games with a standalone `.x86_64` or
extensionless executable, can be selected by their folder or executable. A
Linux program beside Windows ones only counts when it is named like one of them
(`Game.x86_64` beside `Game.exe`) or is a .NET program's starter (`Launcher`
beside `Launcher.runtimeconfig.json`, a launcher that may start its Windows
programs through Wine), so a Windows game's Linux server or helper does not
decide how it runs. If an archive lost a launcher's executable bit, it
still runs, and the install stays as it is. A script runs through its
interpreter. A program runs from a copy in the sandbox's install changes; on
Btrfs or XFS, with the game on the same filesystem as the sandbox, that copy
takes no extra space. The copy is replaced when the game is updated, and removed
once the original is executable again. An AppImage runs the same way. The
sandbox has no FUSE to mount it with, so the AppImage unpacks itself into the
sandbox's private `/tmp` at each start and removes that copy when it ends:
a large AppImage starts more slowly, and while it runs, the unpacked copy
takes up memory.

Open **Engines…** in the manager menu for the Godot runtimes and Ren'Py SDKs
that Windows-only Godot and Ren'Py games run on natively (see
[below](#renpy-games-released-for-windows-only--renpy-sdk)). It lists the
versions installed, with their folders, and the versions the library's games
still need, each with a **Download** button. Any other version can be typed in
and downloaded. **Remove** deletes a runtime the manager installed, or one
unpacked the same way by hand; the Godot editor's own export templates are
listed but left to the editor. The page of a game running under Proton for
want of its runtime has the same **Download** button under **Files**, or says
why the game cannot run natively. A download shows its progress in both
places, and the games' labels change as soon as it is installed. The section
also lists the Proton and NW.js installs found.

Open **Game folders…** in the manager menu to set default search locations for
external games, then choose **Save and search**. On startup and library refresh,
the manager shows the library straight away, then searches those locations
and up to three folder levels below them for missing games in the background.
It reuses the names and listings of unchanged folders across launches,
checking nested folders independently so moves below the top level are
still found. A folder matches when `sandbox-game` would give it the same
sandbox name as the game's original folder or, for older entries without a
recorded location, as the sandbox itself (a sandbox named with `--name` cannot
be matched this way). A folder that only one missing game matches, and no other
sandbox uses, reconnects to the existing sandbox, keeping custom display names,
settings and saves. Entries still showing the sandbox name take their display
name from the game folder. Otherwise **Locate game** shows the matches to
choose from, or a folder chooser. Symbolic links inside search locations are
skipped. A game on a drive that is not connected keeps its saved location until
the drive is back. These locations reconnect games already in the library; use
**Add game** to import another game.

To install a Windows game:

1. Choose **Add game → Install a Windows game** and give it a name.
2. Select a Proton runner. **Choose another Proton folder** accepts a build
   such as DWProton unpacked elsewhere.
3. Choose an `.exe` or `.msi` installer, and enable internet access if it
   needs to download game files. Alternatively, create the sandbox first and
   use **Run installer** later.
4. Complete the installer and close it. Open **Programs**, refresh the list,
   and choose **Use for Play** beside the installed game or launcher.

The installer and game share one persistent Windows prefix. The installer's
folder is available read-only while it runs, including any adjacent files it
needs. An installer saved directly in the home folder, Downloads or another
standard user folder sees only itself, its split archives (`setup-1.bin`) and,
for an `.msi`, the `.cab` files beside it. Give an installer that needs other
files beside it a folder of its own. Files installed into the Windows C: drive
and changes to the game folder stay in the sandbox. Additional installers run through **Programs →
Run installer** while the sandbox is stopped. Wine configuration and the
registry editor are available there too.

**Settings** uses the same preferences as the Nautilus scripts, including
runner, display, network access, mod loaders and environment variables. The
environment variables shown are those saved for the selected **Save for**
choice; a game's own list replaces the defaults' list. Save changes before
launching; changes apply on the next launch. **Logs** shows
the latest launch output, with an option to open the full log file.

The manager menu's **Default settings…** (**Ctrl+,**) opens a separate window
for viewing and editing the defaults, including the uid backend and seccomp
filter. It works with an empty library and shows settings for every runtime.
**Save defaults** applies the changes; closing the window leaves unsaved changes
alone. Each game's own settings still take precedence.

**Delete sandbox** removes its captured files, saves and Windows prefix after
confirmation. An existing game folder outside the sandbox is kept. A Windows
game installed into the sandbox is deleted with it.

**Remove Windows prefix**, in **Overview**, **Maintenance**, appears when a game
used to run under Proton and now runs natively. It removes the prefix the game
left behind, moving Godot and Ren'Py saves made under Proton to where the game
now looks. Any other files games left in the prefix's user folders are kept in
the sandbox folder, in `prefix-userdata`, laid out as on drive C:, and so is
the prefix's registry when games keep settings there; a dialog lists them, and **Files** offers to open that folder. Running the game under
Proton again makes a new prefix.

## Dependencies

Package names vary between distributions; the binary is what matters, and the
names below are the common ones. Where a name differs sharply it is called out.

### Required

| Binary | Usual package | Why |
|---|---|---|
| `bwrap` ≥ 0.8 | `bubblewrap` | the sandbox itself; 0.8 added `--disable-userns` |
| `bash` ≥ 4.0 | `bash` | `mapfile`, associative arrays, `${var,,}` |
| `python3` | `python3` | `sandbox-seccomp` compiles the filter with it |
| `flock` | `util-linux` | prevents concurrent launches from writing to the same prefix and overlay |
| `libseccomp.so.2` | `libseccomp2` / `libseccomp` | the filter compiler, loaded through ctypes; every systemd install has it, and the Python bindings are *not* needed |
| `awk`, `sed`, `find`, `sort`, `realpath` | `gawk`, `sed`, `findutils`, `coreutils` | standard, present everywhere |

The default graphical mode also requires gamescope and a Wayland session.
`--wayland` bypasses gamescope for native Wayland games; `--headless` requires
neither. `--host-x11` is an explicit, less isolated option for X11 sessions.

`bwrap` must **not** be the setuid build: `--disable-userns` does not work
there, so every launch fails. No current distribution needs it, since
unprivileged user namespaces cover what setuid was for. Where a system disables them
(`kernel.unprivileged_userns_clone=0`, or an AppArmor restriction on Ubuntu
24.04+), nothing here will run until that is lifted.

### Required for the desktop app and Nautilus scripts

| Binary | Usual package | Why |
|---|---|---|
| `nautilus` | `nautilus` | the scripts are Nautilus scripts |
| GTK 4, libadwaita and Python PyGObject | see below | desktop manager, preferences, launcher picker, error windows and confirmations; the manager needs libadwaita ≥ 1.5 |
| `notify-send` | `libnotify` / `libnotify-bin` / `libnotify-tools` | launch and warning notifications; fallback for error messages |

The dialogs use GTK 4 and libadwaita through the system Python bindings.
On Debian/Ubuntu, install `python3-gi`, `gir1.2-gtk-4.0` and `gir1.2-adw-1`;
on Fedora, `python3-gobject`, `gtk4` and `libadwaita`; on openSUSE,
`python3-gobject`, `python3-gobject-Gdk`, `typelib-1_0-Gtk-4_0`,
`libgtk-4-1` and `typelib-1_0-Adw-1`. See
[PyGObject's installation guide](https://pygobject.gnome.org/getting_started.html)
for other distributions. Without them, preferences and launcher pickers cannot
open, and the stop script leaves the game running when it cannot ask for confirmation.

Only the file-manager scripts are Nautilus-specific, and only for how they learn what was
selected — `sandbox-game` itself has no GUI dependency at all. Another file
manager with a scripts or custom-actions feature can call them the same way if
it sets `NAUTILUS_SCRIPT_SELECTED_FILE_PATHS`; otherwise they fall back to the
working directory.

### Per feature

| Feature | Needs | Notes |
|---|---|---|
| overlay on a `bwrap` built without `--overlay` | `fuse-overlayfs` | fallback only |
| `--mangohud` | `mangohud` | |
| MangoHud in a 32-bit game | the 32-bit libraries | `lib32-mangohud`, `mangohud-32bit`, `mangohud.i686`, `mangohud:i386` — the distribution's spelling |
| `--gamescope` | `gamescope` | |
| Per-game taskbar icons for gamescope without security contexts | `cc` and libc headers at install time | On openSUSE, install `gcc` and `glibc-devel` and rerun `./install.sh` |
| `--wayland-x11 --x11-backend=satellite` | `xwayland-satellite`, `Xwayland` | separate desktop windows for X11 launchers |
| `--gamescope` **and** `--mangohud` | `mangoapp` | bundled with `mangohud` on some distributions, a separate package on others |
| resolution list in the gamescope dialog | `xrandr` or `wlr-randr` | `xrandr` may live in `xorg-xrandr` or `x11-xserver-utils` |
| memory, CPU and task limits | `systemd-run` and a systemd user session | without one the game still starts, with a warning and no limits |
| Tab completion in bash | `bash-completion` | installed by default on most distributions; the completions are loaded through it |
| `SANDBOX_SEPARATE_UID=1` | `newuidmap`, `newgidmap`, `nsenter`, `setfacl`, `fuse-overlayfs` | `uidmap` on Debian and Ubuntu; see [A uid of its own](#a-uid-of-its-own) |
| `--net` | `pasta` and `ip` | `passt` and `iproute2`; `pasta` is often already there as podman's network backend |
| Ren'Py SDK downloads (`sandbox-get-runtime`) | `gpgv` | `gpgv` on Debian and Ubuntu, `gnupg2` on Fedora, `gpg2` on openSUSE; checks the release's signature, and without it nothing is downloaded |
| `--dotnet` | a .NET runtime | the distribution's package, or Microsoft's install script into `~/.dotnet` |
| playback-only sound (`install.sh --restrict-audio`) | PipeWire 1.6.6 or later with `pipewire-pulse`, WirePlumber 0.5 with permission managers, a systemd user session | checked with PipeWire 1.6.9 and WirePlumber 0.5.17; the tests use `pactl`, `pacat` and `parec` (`pulseaudio-utils`) |

`bwrap --overlay` is the preferred path and is compiled in on most
distributions — check with `bwrap --help | grep overlay` — and `fuse-overlayfs`
is only the fallback for builds that lack it. A missing `mangoapp` is a warning,
not an error: the game still starts, without the overlay.

### Per engine

None of these are packaged with the project; each is found at runtime, and only
the ones actually used need to exist.

#### RPG Maker MV/MZ — NW.js

Any Linux NW.js build. Searched for under `~/.config/nvm`,
`~/.local/share/nwjs` and `~/nwjs` as a directory named `nwjs-*linux*`, newest
by version; `NWJS_DIR=/path` overrides. A game can choose another found build
in its preferences (`nwjs=VER`, the version in the directory name), and
`sandbox-game --list-nwjs` prints what was found, newest first. Downloading a
build from [nwjs.io](https://nwjs.io/) and unpacking it into
`~/.local/share/nwjs/` works, as does `npm install -g nw`, which lands one at
`.../node_modules/nw/nwjs-*-linux-x64` — the search finds that as-is.

RPG Maker ships `package.json` with an empty `"name"`, which NW.js refuses to
start with. The launcher fills it in with the game's folder name; the edited
copy is a captured write in `overlay/rw/`, and a name that is already set is left alone.

Some MV/MZ games come as a single `Game.exe`: NW.js for Windows with the
game's files packed inside by [Enigma Virtual Box](https://enigmaprotector.com/en/aboutvb.html).
The launcher recognises such an `.exe` (its `.enigma1` section and a packed
`package.json` or `index.html`) and runs the game with the Linux NW.js instead
of Proton, as long as the folder has no Linux build or other NW.js app first.
Before NW.js starts, `sandbox-evb-unpack` takes the packed files out, inside
the game's sandbox, into `/game`: they become captured writes in
`overlay/rw/`, and the install stays as it came. That happens on the first
start and again only when the `.exe` changes. **Reset install** removes the
unpacked files along with the rest of `overlay/rw/`, so the next start
unpacks them again. Save files are kept, as for any game.

Only what Enigma Virtual Box puts in the `.exe`'s own folder is unpacked.
Files it maps to Windows folders such as `%Application Data%` are left out, and
so are the Windows NW.js runtime's files beside the `.exe` (`*.exe`, `*.dll`,
`*.pak`, `locales/`, `swiftshader/`), which the Linux NW.js replaces. Names
that would leave the game folder, and links in place of a folder, stop the
unpacking with an error in the log. The format follows
[evbunpack](https://github.com/mos9527/evbunpack) (Apache-2.0); files packed
with compression take longer to unpack than stored ones. **Launch with**
Proton in the preferences runs the `.exe` itself instead, as before.

Other engines export to NW.js for Windows too, TyranoBuilder (before its
Electron-based version 5) and Construct among them. Their game comes as a zip
holding the NW.js app: a `package.nw` file beside the Windows runtime, or the
same zip appended to the runtime's `.exe`. The launcher recognises either
form when the zip has `package.json` at its top, as NW.js requires. An
`.exe` only counts when the Windows NW.js runtime's `nw.pak` or `nw.dll` is
beside it. `sandbox-evb-unpack` unpacks these games the same way, once per
version of the file, leaving out the same runtime files and refusing the same
names. A `package.nw` that is a folder needs no unpacking: the game runs from
it directly, and its sandbox is the folder above it, as with `www`.

RPG Maker games are made on Windows, where file names ignore case, and plenty
ask for `img/pictures/B.png` when the file is `b.png`. Wine lets that pass;
NW.js on Linux does not, and the game shows an invisible character or stops on
"Failed to load". So the launcher binds `nwjs-casefold.js` into the sandbox
read-only and names it in `package.json` as `"inject_js_start"`, which has
NW.js run it before any of the game's own scripts. It looks up each file the
game asks for through an image, a sound, a video, a font, XHR or `fetch`, and
when the path names nothing but does once case is ignored, sends the request
to the file that is there. Paths that exist as written are passed on
untouched. **File names** in the preferences turns it off per game
(`casefold=0`), and the entry comes out of `package.json` again. A game that
injects a script of its own keeps it, and goes without the correction; the log
says so. Plugins that read files through Node's `fs` are covered as well: its
read calls are wrapped the same way on the module `require("fs")` returns, and
so are calls that change or remove a file that already exists. Calls that
create a file resolve only the folders above the name, never the name itself,
so a save lands in an existing `Save` or `save` folder.

Two optional RPG Maker MV/MZ plugins come with the launcher, both off unless
chosen per game or in the defaults:

- **Save slots** (`save_slots=1`) gives the save screen 500 slots instead of
  the game's own number, usually 20; a game that has more keeps them. On MV it also keeps the save list from
  re-reading the global save information for every slot it draws.
- **Copy dialogue to the clipboard** (`text_hook=1`) copies each message as it
  opens: the speaker's name on a line of its own (MZ), the text with names and
  variables filled in as the game shows them, and any choices below it. Colour,
  icon and other drawing codes are left out. This feeds a translation tool or a
  dictionary that watches the clipboard. The game uses the clipboard of the
  display it runs on. On native Wayland and the host X server, that is the
  desktop's. A private gamescope X server may not pass it on.

Each chosen plugin is bound into the sandbox read-only. Before NW.js starts,
it is copied into the game's `js/plugins/` and added at the end of
`js/plugins.js`, so it overrides a plugin of the game's that sets the same
thing. Both edits are captured writes in `overlay/rw/`. When a plugin is no
longer chosen, its entry and copy are removed on the next start. A
`plugins.js` that does not parse as the JSON list RPG Maker writes is left
alone, and the log says so. Games with no `js/plugins.js`, such as other NW.js
engines, are not touched.

NW.js is Chromium, and tells the sound server it is "Chromium" like every
Chromium browser, so an audio router (pulsemeeter, qpwgraph rules) would send
the game wherever the browsers go. The launcher renames its sound client to
the game's folder name (non-alphanumerics as `_`), the name its process runs
under too. For WirePlumber to remember the game's device apart from the
browsers', it also takes `--restrict-audio`: see [Sound](#sound).

**WebGL** in the preferences (`webgl=vulkan`) starts NW.js with WebGL on
ANGLE's Vulkan backend
(`--use-angle=vulkan --enable-features=Vulkan,DefaultANGLEVulkan,VulkanFromANGLE`).
Left to itself, Chromium runs WebGL on OpenGL ES under Wayland, not the
desktop OpenGL it uses on X11. With Mesa on an RX 9070, that drew an RPG Maker
lighting plugin's darkness solid black beyond a circle around the player, most
likely because the driver computes the shader's `mediump` in 16 bits, which
only OpenGL ES honours. Under Vulkan, as under X11, it draws correctly on the
GPU. Whether it helps depends on the GPU and driver, so it is off unless
chosen; it applies whichever display the game uses.

#### Windows games — Proton

Any Proton install, meaning any directory holding an executable `proton`
script — that test also rejects the plain Wine builds people drop into
`compatibilitytools.d`. Searched under Steam's `compatibilitytools.d` and
`steamapps/common`, native and Flatpak, plus
`/usr/share/steam/compatibilitytools.d`, and native and Flatpak Bottles runner
folders; newest wins, ranked by the timestamp in
each `version` file. `--proton=VER` matches by name substring or takes a path,
and `PROTON_DIR=/path` overrides the search entirely. `sandbox-game
--list-proton` prints what it found.

Steam does not have to be running, or even installed, as long as a Proton
directory exists somewhere on the list — unpacking a Proton-GE release into
`~/.steam/root/compatibilitytools.d/` is enough. The prefix is always built
fresh under the capture directory, so existing Steam prefixes are never touched.
The Proton install is never changed either: it is mounted with an overlay whose
writes are thrown away when the game exits. Valve's Proton builds need that,
since they lock a file in their own folder on every start.

Wine saves the prefix's registry every 30 seconds while a game runs, but never
makes sure it reached the disk. A crash or power cut soon after can leave
`system.reg` and `user.reg` empty (XFS does), and Wine then calls the prefix a
32-bit installation and starts nothing. Before and after each launch, the
sandbox keeps a copy of each registry file that is still whole in
`registry-backup/`, and puts it back over one that is not; the launch log says
so, and the damaged file stays beside it as `system.reg.damaged` and the like.

Proton normally starts a game through its own `steam.exe`, which makes Windows
programs believe a Steam client is running. There is never one in the sandbox,
so a launcher that can also sign in through Steam would offer only a Steam
login that cannot work. Proton builds that support umu's non-Steam mode, such
as GE-Proton and builds based on it, therefore start programs with plain Wine,
as umu does for games that are not from Steam. A game that only runs when
started the way Steam starts it can have **Start through Proton's Steam
stand-in** turned on in its preferences (`steam=1`, or `--steam` from the
shell). Valve's own Proton builds always use `steam.exe`.

Games never get a tray to put icons in: there is no host X11 and no D-Bus in
the sandbox. Wine then shows a game's tray icons in a small window of its own.
Turn on **Hide Wine's tray icon window** (`hide_tray=1`, or `--hide-tray`) to
keep that window closed. The sandbox sets `ShowSystray=0` under
`HKCU\Software\Wine\Explorer` in the prefix before Wine starts, so the
setting applies from the first launch after the prefix exists. Turning it off
removes that value again, but one set by hand, for example with
`regedit`, stays.

Under gamescope, Proton removes every window's frame: a Windows game's window
is shown without its title bar and also without its menu bar. Some games,
visual novels in particular, keep commands such as saving and loading in that
menu bar. Turn on **Keep menu bars under gamescope**
(`gamescope_frames=1`, or `--gamescope-frames`) to keep it. Gamescope draws no
title bars of its own, so only the menu bar comes back. Proton has no setting
for this and spares only a short list of Steam games, by their app ID. The
option gives the game the app ID of one of them (`SteamGameId=613830`); in the
Proton builds checked, nothing else reads that ID. Proton's log, when enabled,
is then named `steam-613830.log`. The option applies only where gamescope is
the X server, and not together with **Start through Proton's Steam stand-in**,
where the ID would also name the Steam game that `steam.exe` stands in for. A
`SteamGameId` set in the game's environment still takes precedence.

Proton's Wine gives every game's windows the same app ID, `steam_proton`, so
the desktop cannot tell which game a window belongs to. The sandbox sets
`WINE_WMCLASS` to the sandbox name, which builds that read it, such as
DWProton, turn into `steam_app_NAME`; others ignore it. An explicit `env=`
entry still wins.

Proton games also get `/dev/ntsync` where the kernel has it (6.14 and newer):
Windows' thread synchronisation done in the kernel instead of by wineserver or
fsync, which Wine and Proton builds that know it use on their own, to the
benefit of CPU-bound games. It is a young driver, one more within a game's
reach, so no other engine gets it. `sandbox-game --check` says whether it is
there and can be opened.

Proton runs on the system's libraries, not Steam's runtime. Many Windows
installers and launchers are still 32-bit programs, and most Proton builds
run those with a 32-bit Wine, which needs the distribution's 32-bit glibc
and the 32-bit libraries its display, font and sound drivers use: X11 and
Wayland client libraries, xkbcommon, EGL and OpenGL, FreeType, Vulkan and
GnuTLS. Without the 32-bit glibc such a program fails at once with
`/lib/ld-linux.so.2: could not open`. Without the others it may start and
never open a window. These packages are usually named with a `-32bit`,
`lib32-`, `.i686` or `:i386` suffix or prefix, depending on the distribution.
`sandbox-game --check` names any library the Proton builds it finds cannot
load.

Videos go through GStreamer. Proton brings its own plugins, built for Steam's
runtime, and outside it some cannot load: its FFmpeg plugin, which decodes most
video, needs a `libvpx.so.9` that current distributions no longer ship. A game
then fails to play its videos, and may blame the network. So both Proton games
and native launchers using **With Proton** get the system's GStreamer plugins
too, searched before Proton's, as Flatpak apps use their runtime's. Install
the distribution's GStreamer plugin packages
(good, bad, ugly and libav) for the formats games use. For H.264, the most
common one, FFmpeg with H.264 may be needed from an extra repository (Packman on
openSUSE, RPM Fusion on Fedora) or the OpenH264 plugin with Cisco's library.

Games that stream their videos over HTTPS hit one more snag on distributions
whose GnuTLS takes its default settings from the system crypto policy, such as
openSUSE and Fedora. Wine switches that policy off for its own TLS, which also
leaves the default empty for GStreamer's downloads, and every connection fails.
The sandbox has GLib, which GStreamer downloads through, ask for GnuTLS's own
`NORMAL` settings by name (`G_TLS_GNUTLS_PRIORITY`) instead, which is no
stricter than Wine intended. Wine's own TLS is left as Wine sets it up: given
any other policy file, Wine would drop the TLS versions programs ask for, and
installers such as Microsoft's WebView2 setup then fail to connect.

##### Native Wayland with X11 launcher windows

Some Proton builds can select the graphics driver per process: the game uses
native Wayland while a launcher or browser helper uses X11. Choose **Native
Wayland + private X11 (split)** in Display settings for this arrangement.
The game talks to the desktop's Wayland compositor, as with native Wayland;
X11 windows run through gamescope's private Xwayland by default. The host's
X server and authentication cookie are kept out of the sandbox.

This requires a runner implementing `WINE_GRAPHICS_DRIVER` and per-process
X11 selection, such as [DWProton 11.0-14](https://github.com/dawn-winery/dwproton-mirror/releases/tag/dwproton-11.0-14).
The runner supplies its own launcher selection. **X11 executable (optional)**
adds an executable basename or Windows path fragment through
`PROTON_USE_X11_EXCLUSIVE`; leave it blank to use only the runner's selection.

```sh
sandbox-game --proton=DWProton --wayland-x11 --x11-exe=Launcher.exe ~/Games/Example /game/Launcher.exe
```

For separate launcher windows on the desktop, choose **Satellite** in
**Private X11 backend**, or add `--x11-backend=satellite` to that command.
This optional backend requires `xwayland-satellite` and `Xwayland` on the host.
They are taken from the user's `PATH`, `~/.cargo/bin` included, and mounted into
the sandbox read-only.
It starts a private X server for this sandbox and keeps it running until the
game exits. Closing a launcher window leaves that server and the game running;
if the server fails, the launch ends. The game starts once Xwayland answers,
within 30 seconds; set `SANDBOX_X11_TIMEOUT` to a number of seconds on a
slower machine. Gamescope remains the default.

Satellite uses the desktop's window management and scaling. Gamescope's
resolution and fullscreen settings do not apply; saved arguments are kept for
switching back. Explicit `--gamescope` or `--gamescope=ARGS` is rejected
with satellite.
Satellite's window positioning and Wine scaling can differ from gamescope;
test launcher popups and mixed Wayland/X11 coordinates with the runner in use.
If launcher popups crash satellite with `destroyed popup not top most popup`,
use the project's [private satellite build](docs/satellite.md).

With the default gamescope backend, its window opens beside the game's when
the first X11 program starts. Closing it ends the X11 programs in it, such as
a launcher, but not the game, and the next X11 program opens it again. A
launcher closed this way counts as a normal exit, not a failure with exit
code 1. It stays a window: fullscreen, it would cover the game, so the
fullscreen setting is ignored in this mode. Gamescope's resolution applies
to the X11 windows; the native
Wayland game uses its own window and display settings.

Wine places the X11 windows on the same desktop as the game: the monitors
side by side at their full pixel size, so two 4K monitors at 150% scaling make
a 7680×2160 desktop. Gamescope's X screen is made that size at launch, read
from the compositor's monitor layout, so every window lies on it and clicks
land where the pointer is drawn. The size of gamescope's own window does not
change. Monitors added or rearranged while the game runs only take effect at
the next launch. A nested size set by hand (`-w`/`-h` in gamescope's
arguments) is kept as is.

MangoHud wraps the
whole Proton command in this mode, so X11 launcher windows can show the
overlay too. Its shortcut polling normally keeps an X11 connection open even
inside a native Wayland game, which terminates the game when gamescope closes.
With the gamescope backend the sandbox clears MangoHud's shortcut bindings,
keeping the overlay and configured FPS limit working without that connection.
Its hotkeys for toggling the overlay, changing limits and starting recordings
are therefore unavailable with that backend. Satellite keeps the shortcuts
enabled. Other MangoHud settings still apply, including per-executable config
files and explicit `MANGOHUD_CONFIG` values. If the
config hides the overlay with `no_display`, set `no_display=0` to show it.

##### Mods: BepInEx, MelonLoader and other DLL loaders

Mod loaders for Windows games hook in through a DLL named after a Windows one,
placed beside the `.exe`: BepInEx uses `winhttp.dll`, MelonLoader
`version.dll`, UE4SS `dwmapi.dll`, ASI loaders `dinput8.dll` and others.
Windows loads the copy in the game's folder first. Wine uses its own built-in
copy unless told otherwise, so without that the mod loader never runs.

Turn on **Mod loaders** in the preferences (`mod_loaders=1`, or
`--mod-loaders` from the shell). Wine then takes the game's own `winhttp`,
`version`, `winmm`, `dinput8`, `dsound` and `dwmapi` over its built-in ones,
and still uses its own where the game has none. Games ship Microsoft's own
copies of DLLs such as `xinput1_3.dll` and `d3dx9_*.dll`, and Wine's versions
of those work better, so they stay off the list. For any other DLL, add an
`env=WINEDLLOVERRIDES=name=n,b` line to the game's preferences file. Wine goes
by the last entry for a DLL, and `env=` comes after this setting, so it wins.

Install the mod loader into the game's folder as its instructions say. Some
things to know:

- Whatever the game or the mod loader writes in its folder lands in the
  sandbox's `overlay/rw/` (see [What lands where](#what-lands-where)). Once a file
  such as a BepInEx config has been written there, that copy hides the one in
  the game's own folder, so edit it under `overlay/rw/`, or put new plugins there.
  `--reset-install` throws these changes away, configs included.
- BepInEx 6 for IL2CPP games downloads Unity's base libraries on its first
  start, and then takes a while generating its own files. Give that one
  start internet access, or download the zip by hand and put it in
  `BepInEx/unity-libs/`. BepInEx 5, for Mono games, downloads nothing.
- If nothing loads, look for `BepInEx/LogOutput.log` under `overlay/rw/`. If it is
  missing, the mod loader's DLL never ran.

#### RPG Maker XP/VX/VX Ace — mkxp-z

[mkxp-z](https://github.com/mkxp-z/mkxp-z) reimplements the RGSS runtimes, so
these games run as native Linux programs with no Wine anywhere.

**Getting a binary is the awkward part.** The project publishes no tagged
release builds — the binaries only exist as GitHub Actions artifacts. Open the
[Actions tab](https://github.com/mkxp-z/mkxp-z/actions), pick a recent
successful run, and take the Linux artifact from its Artifacts section. For
reference, one such artifact is
[actions/runs/31271704080/artifacts/9026102487](https://github.com/mkxp-z/mkxp-z/actions/runs/31271704080/artifacts/9026102487).

Two things about those downloads:

- **Downloading needs a GitHub sign-in.** Artifact links are not public. An
  anonymous `curl` or `wget` gets an HTML login page saved under the name of a
  zip, which then fails to unpack for no obvious reason. Download it in a
  browser that is logged in.
- **Artifacts expire**, 90 days after the run by default. A link that worked
  once will eventually 404, including the one above — take a current run rather
  than assuming an old link still resolves.

Building from source is the other option, and the only one for anything
newer than the last successful CI run.

Unpack the archive whole into `~/.local/share/mkxp-z/`, so the binary sits
directly beside the rest:

```
~/.local/share/mkxp-z/
├── mkxp-z.x86_64
├── mkxp.json
├── scripts/preload/
└── stdlib/
```

That layout is not optional: mkxp-z resolves `stdlib/`, `scripts/` and
`mkxp.json` relative to *its own binary*, never the working directory, so a
binary moved out on its own will not start. Also searched under
`~/.local/lib/mkxp*`, `~/mkxp*` and `/opt/mkxp*`;
`MKXP_DIR=/path` overrides. Not under `~/Games`: downloaded games usually go there, and a game
folder made to look like a runtime would then run other games.

[Kawariki](https://github.com/Orochimarufan/Kawariki) (GPL-3.0) is a preload
that patches Windows-only RGSS scripts and plugins. It is not bundled: it is
searched for under `~/.local/share/kawariki*`, `~/.local/lib/kawariki*`,
`~/kawariki*` and `/opt/kawariki*`, and
`KAWARIKI_DIR=/path` overrides. Its preload entry point is added last in the
captured `mkxp.json`, after `win32_wrap`, as Kawariki's own launcher does.
When a game's scripts call `Win32API.new`, Kawariki replaces the stock
Win32API, `win32_wrap`'s included, with its own: the common kernel32 and
user32 calls (ini files, key state, cursor and window queries) are
implemented, and any other call becomes a stub that does nothing and says so
in the log. A game that worked better with `win32_wrap` alone can turn
Kawariki off with `kawariki=0`. The root is mounted read-only at `/kawariki`;
a game without Kawariki installed runs without it.

Japanese games want a Japanese font installed — VL Gothic is the usual one — for
`fontSub` in `mkxp.json` to have anything to substitute.

#### Pixel Game Maker MV / Action Game Maker MV — Linux player

Download the Linux player bundle from
[PGMMV-decrypt](https://github.com/nosini/PGMMV-decrypt/releases/latest) and
unpack it whole into `~/.local/opt/` or `~/.local/share/`, keeping its
`pgmmv-player*` directory with `bin/`, `lib/` and `share/` together. This uses
the [Linux port of PGMMV](https://github.com/nosini/PGMMV) with the decoder
built in, so encrypted exports and plain editor projects use the same launcher.
`PGMMV_DIR=/path/to/bundle` or `--pgmmv=/path/to/bundle` overrides the search.

Like the other runtimes, the bundle is installed and updated by hand;
`./install.sh` never copies one. A self-built bundle kept in this checkout as
`pgmmv-player-decrypt/` (ignored by git) is found only when `sandbox-game` runs
from the checkout.

Right-click the game folder or its `player.exe` and choose **Sandbox game**.
The launcher recognises `data/project.json` (also under `Resources/`) and uses
the Linux player. A `.sh` launcher still takes precedence. From the shell:

```sh
sandbox-game --pgmmv ~/Games/SomePixelGameMakerGame
```

The bundle is mounted read-only at `/pgmmv`, and the game runs at `/game`.
Saves in the player's home go under `~/game-sandboxes/<name>/home/`; saves and
`action_log.txt` written into the game folder go into its overlay. Games with
movies need system VLC; games that require Windows DLL plugins may not work
with the Linux player. Use `--proton` explicitly to run their Windows player.

#### Ren'Py games released for Windows only — Ren'Py SDK

A Ren'Py game released for Windows only can still run as a native Linux
program. Ren'Py makes its Windows package by leaving out two things a Linux
release has: the Linux runtime in `lib/py3-linux-x86_64/` (`py2-linux-x86_64`
for Ren'Py 7.4 to 7.8, `linux-x86_64` before that) and the `NAME.sh`
launcher. Everything else — the engine's own Python in `renpy/`, the game in
`game/`, `NAME.py` and the Python library in `lib/` — is the same on every
platform. The Ren'Py SDK of the same version holds both missing parts.

In Sandbox Manager, the game's page and **Engines…** in the menu download it
with one click. From the shell, `sandbox-get-runtime` downloads the SDK the
game needs, checks it against the SHA-256 in the release's `checksums.txt`, and
unpacks it into `~/.local/share/renpy-VERSION-sdk/`. Every release since
6.99.12 signs that file with Ren'Py's release key (Tom Rothamel's, fingerprint
`FAFD 1498 44CD 47EA 464B A5C8 10B3 CD3B 7EB3 1D66`), which the project ships
as `renpy-release-key.asc`. The signature is checked with `gpgv` before
anything else is downloaded, and an SDK without a valid one is not installed.
Older releases were never signed; for those, that the SDK is Ren'Py's own
rests on HTTPS to renpy.org:

```sh
sandbox-get-runtime ~/Games/SomeRenpyGame     # reads the version from the game
sandbox-get-runtime renpy 8.3.7               # or names it
```

By hand: download the SDK of the game's version from
[renpy.org/dl](https://www.renpy.org/dl/), as `renpy-VERSION-sdk.tar.bz2`, and
unpack it into `~/.local/share/`, which makes `renpy-VERSION-sdk/` there. The
version is the first three numbers of `version` in the game's
`renpy/vc_version.py` (from Ren'Py 7.4 on), or of `version_tuple` in
`renpy/__init__.py` (before). When the SDK is missing, the launch notification
names the version to get. It has to be that version: Ren'Py's compiled modules
are in the runtime and must match the game's `renpy/`. Another build of the
same release (8.3.7 for a game made with 8.3.7.24061811) will do, with a note
in the log. Several SDKs can be unpacked side by side. They are also searched
under `~/.local/opt/renpy*`, `~/renpy*` and `/opt/renpy*`;
`RENPY_SDK_DIR=/path/to/sdk` overrides. Not under `~/Games`: downloaded games usually go there, and a game
folder made to look like a runtime would then run other games.

Right-click the game folder or its `.exe` and choose **Sandbox game**. A
Ren'Py game is recognised by `renpy/` and `game/` beside `NAME.py` and
`NAME.exe`, with no `.sh` and no Linux runtime of its own. With its SDK
unpacked it runs natively, and the library lists it as **Ren'Py · Linux
runtime from its SDK**. Without the SDK it runs under Proton as before, listed
as **Ren'Py · Windows build · Proton**. **Launch with Proton** in the
preferences keeps it there either way. From the shell:

```sh
sandbox-game --renpy ~/Games/SomeRenpyGame
```

Nothing is copied and the game folder is not changed. Each file of the SDK's
Linux runtime is mounted read-only into `/game` where a Linux release has it,
the runtime's starter a second time under the game's name, and the SDK's
`renpy.sh` as `/game/NAME.sh`. The game then starts through that `.sh`,
exactly as a Linux release does. The empty mount points those mounts need are
all that lands in the game's overlay. Saves go to `game/saves` in the overlay
and to `~/.renpy` in the sandbox's home, as for any Ren'Py game.

Saves made under Proton carry over: when the sandbox's Wine prefix has
`AppData\Roaming\RenPy` with something in it, that folder is bound at
`~/.renpy` for the native game, which then reads and saves there. When
`~/.renpy` already holds saves of a native run, those are what the game sees,
and the launch notes that the Proton run's were left out.

This covers all three runtime layouts named above. It does not help a game
that ships Windows-only Python modules (`.pyd` files) or DLLs of its own;
such a game needs Proton.

#### Godot games exported for Windows only — official export templates

A Godot game exported for Windows is `NAME.exe` beside `NAME.pck`, or with the
pack embedded at the end of `NAME.exe`. The official Linux release runtime
loads `NAME.pck` from the folder of its own executable, so the game runs
natively with the runtime of the same engine version.

In Sandbox Manager, the game's page and **Engines…** in the menu download it
with one click. From the shell, `sandbox-get-runtime` does the same. It reads
only the Linux release runtime and `version.txt` out of the version's export
templates on [godot-builds](https://github.com/godotengine/godot-builds/releases),
about 25 MB of the 1 GB archive, and checks each file's CRC-32 from the
archive. That catches a damaged download; that the runtime is Godot's own
rests on HTTPS to GitHub. They go into `~/.local/share/godot-VERSION-stable-runtime/`, apart
from the Godot editor's own templates folder:

```sh
sandbox-get-runtime ~/Games/SomeGodotGame     # reads the version from the game
sandbox-get-runtime godot 4.3                 # or names it: 4.4.1, 3.6, 4.5-rc2
```

The export templates of that version, installed by the Godot editor from
**Editor > Manage Export Templates**, work as well. By hand, for Godot 4.x,
download `Godot_v4.3-stable_export_templates.tpz` (or the
game's version) from
[godot-builds](https://github.com/godotengine/godot-builds/releases), then
unpack its Linux runtime into the templates folder:

```sh
mkdir -p ~/.local/share/godot/export_templates/4.3.stable
unzip -j Godot_v4.3-stable_export_templates.tpz \
  templates/linux_release.x86_64 templates/version.txt \
  -d ~/.local/share/godot/export_templates/4.3.stable
```

Godot 3.x uses `~/.local/share/godot/templates/3.6.stable/` and
`templates/linux_x11_64_release`. On aarch64 the files are
`linux_release.arm64` and `linux_x11_arm64_release`. Runtimes are found under
`$XDG_DATA_HOME/godot/export_templates` (4.x) and `$XDG_DATA_HOME/godot/templates`
(3.x), then under `godot*` in `~/.local/share`, `~/.local/opt`, `~`
and `/opt` (not `~/Games`, where a downloaded game could pass for one), as a template folder itself or its `templates/` subfolder, and as
editor binaries named `Godot_vX.Y.Z-stable_linux.x86_64` (3.x:
`Godot_vX.Y.Z-stable_x11.64`). `GODOT_RUNTIME=/path/to/runtime` or
`--godot=RUNTIME` picks one outright, a runtime file or a template folder;
`GODOT_RUNTIME` wins over `--godot=RUNTIME`.

The engine version must match exactly, major.minor.patch: a 4.4.1 pack on
4.7.2 fails with "Binary GDScript is not compatible", and the reverse with
"Pack version unsupported". Packs do not record stable or rc. An explicit
runtime whose version can be read must match; one whose name and folder say
nothing runs with a note.

Right-click the game folder or its `.exe` and choose **Sandbox game**. A Godot
Windows export is recognised by `NAME.exe` and its pack, with no `.sh` or Linux
program of its own. With the runtime installed it starts natively and the
library lists it as **Godot · Linux runtime**. Without it, and for exports the
runtime cannot run, the game runs under Proton and is listed as **Godot ·
Windows build · Proton**. A runtime downloaded or removed in the manager
updates the label at once; after installing or removing one some other way,
**Refresh library** does. From the shell:

```sh
sandbox-game --godot ~/Games/SomeGodotGame
```

Nothing is copied. The runtime is mounted read-only at `/game/NAME.x86_64` and
the pack at `/game/NAME.pck`, unless the pack already has that exact name.
Godot 4.x gets `--display-driver x11`, or `wayland` under `--wayland`; before
4.3 there is no Wayland driver, so `--wayland` gives way to gamescope's private
Xwayland. 3.x has no display-driver option and starts on X11. `--headless`
adds no driver.

C# builds and encrypted packs stay on Proton, as do games with extra DLLs
beside the executable (the graphics stack's `libEGL.dll`, `libGLESv2.dll`,
`D3D12Core.dll`, `d3d12SDKLayers.dll` and `dxil.dll` are fine), versions
without an official runtime, and games made with a custom engine build. Use
`--proton` or **Launch with Proton** for those.

A native extension (a GDNative `.gdnlib` in 3.x, a `.gdextension` in 4.x)
keeps a game on Proton when the Windows library it names ships with the game,
anywhere in its folder: the Linux runtime cannot load that. Some exports carry
an extension without its library, such as a Steam wrapper left in a build sold
elsewhere. Under Proton it fails to load as well and the game goes on
without it, so such a game runs natively like any other.

Saves made under Proton carry over: when the sandbox's Wine prefix has
`AppData\Roaming\Godot` with something in it, that folder is bound at
`~/.local/share/godot` for the native game. When `~/.local/share/godot`
already holds saves of a native run, those are what the game sees, and the
launch notes that the Proton run's were left out. A project with a user folder of its own
(`application/config/use_custom_user_dir`) keeps its saves in
`AppData\Roaming\<folder>` on Windows and `~/.local/share/<folder>` on Linux;
the folder's name comes from the game's pack, as the engine of its version
works it out on each system, and that folder is bound the same way.

#### KiriKiri games — krkrsdl3

KiriKiri (KAG3) visual novels are recognised by `data.xp3`, any other `.xp3`
archive at the top of the game folder, or a loose `startup.tjs` at the top or
in `data/`. One engine runs all of them natively: krkrsdl3, an SDL3 port of
KiriKiriZ, built from source with a menu bar for the game's own menus by the
[kirikiri-native](https://github.com/nosini/kirikiri-native) project's GitHub
workflow and published as its releases.

In Sandbox Manager, **Engines…** in the menu downloads it with one click, and a
KiriKiri game's page offers it while the game still runs under Proton.
Downloading again installs a newer release when there is one. From the shell:

```sh
sandbox-get-runtime kirikiri                  # the latest release
sandbox-get-runtime kirikiri ~/krkrsdl3       # or a krkrsdl3 built elsewhere
```

Before downloading the engine, `sandbox-get-runtime` checks the release's
`SHA256SUMS` with `openssl` against the bundled ML-DSA-87 and Ed448 release
keys (`kirikiri-release-mldsa87.pub` and `kirikiri-release-ed448.pub`), and
checks the downloaded binary against that signed digest. On systems with
OpenSSL older than 3.5 (without ML-DSA-87), it falls back to verifying the
Ed448 signature alone and prints a note. Each release also carries a GitHub
build provenance attestation, which
`gh attestation verify krkrsdl3-linux-x86_64 --repo nosini/kirikiri-native`
checks when signed in to GitHub. The engine goes to
`~/.local/share/kirikiri/krkrsdl3`;
`KRKRSDL3=/path/to/krkrsdl3` or `--kiri=RUNTIME` picks another one, and one on
`PATH` is used when neither is set and nothing is installed there.

With krkrsdl3 installed, the game starts natively and the library lists it
as **KiriKiri · krkrsdl3**. Archives the engine cannot read, such as encrypted
ones, keep the game on Proton, as does a missing engine. Saves are shared
between the two, so a game can move to krkrsdl3 and back. From the shell:

```sh
sandbox-game --kiri ~/Games/SomeKiriKiriGame
```

#### Native programs that need .NET, or run Wine themselves

Some games come with a Linux launcher of their own, written in .NET, that
downloads the Windows game and starts it with Wine. A private server's launcher
is a typical example. Two preferences cover what such a launcher needs from
outside the sandbox. Both apply only when the game runs natively, through a
`.sh` or the launcher itself.

**.NET runtime.** A .NET program published without the runtime bundled stops
at once with *You must install .NET to run this application*, even when .NET is
installed: the sandbox does not show the home folder or the usual install
locations. When the game folder holds such a program (a
`NAME.runtimeconfig.json` naming a framework, beside a Linux `NAME`), the
preferences offer **.NET runtime**. It is off until turned on. Then
`--dotnet` finds the host's install and mounts it read-only at `/dotnet`. It looks
in `$DOTNET_ROOT_X64` or `$DOTNET_ROOT_ARM64` before `$DOTNET_ROOT`, then
`/etc/dotnet/install_location`, `~/.dotnet`,
`/usr/share/dotnet`, `/usr/lib64/dotnet`, `/usr/lib/dotnet`, `/opt/dotnet`
and beside the `dotnet` on `PATH`. `--dotnet=DIR` names it outright. If a
launch fails with that message, the failure window says which of these to
change.

**Proton for a program that starts Wine itself.** This mounts a Proton install
read-only at `/proton`, without running the game through it: the program
starts Wine when and how it likes. Point the program at
`/proton/files/bin/wine` (the launch log names the path). The Wine prefix it
makes and everything it downloads land in the overlay like any other write.

A launcher that lives in a subfolder of the game, next to the folder it
installs the game into, needs a sandbox for the whole thing. Put a small script
at the top of the folder and right-click that folder:

```sh
#!/bin/sh
# ~/Games/SomeGame/start.sh
cd /game/launcher && exec ./SomeLauncher "$@"
```

Paths the launcher saves for itself are as the sandbox sees them: the install
folder is `/game/...`, not its path on disk.

## Usage

### From Nautilus

**Sandbox game** — right-click the game folder, or the thing inside it that
looks like a launcher: `www`/`index.html`/`package.json` for RPG Maker MV/MZ
(`package.nw` for another NW.js game),
the `.sh`, the `.exe`. A Ren'Py or Unity game
shipping both a `.sh` and a `.exe` runs the Linux build rather than emulating
the Windows one, and an RPG Maker VX Ace game runs under mkxp-z rather than
dragging its `Game.exe` through Wine. A Ren'Py game released for Windows only
runs natively once its SDK is unpacked; see [Ren'Py games released for Windows
only](#renpy-games-released-for-windows-only--renpy-sdk). A Godot game exported
for Windows also runs natively once the official runtime of its exact version
is installed; see [Godot games exported for Windows only](#godot-games-exported-for-windows-only--official-export-templates).
Pixel Game Maker MV games use the Linux
player when their project data is present, including when selecting `player.exe`.
`.exe` files are looked for at the top
level first, then deeper — past a top level with nothing but junk
(installers, uninstallers, crash handlers, redistributables) in it — and
several candidates get a picker, with the junk filtered out.

Full output goes to `~/game-sandboxes/<name>/lastrun.log`, and a failure opens
the last 80 lines in a window. Warnings from the launcher itself (no
playback-only sound, limits it cannot set, a display mode it had to change)
come up as a notification a few seconds into a launch that is going well.

**Sandbox game preferences** — a single window for the launcher, display,
MangoHud, HDR, network, gamescope resolution and fullscreen, and engine settings.
When a Windows `.exe` is present, **Launch with** offers **Automatic** and
**Proton (Windows .exe)**. Proton skips
NW.js, mkxp-z, PGMMV, the Ren'Py SDK runtime, the Godot Linux runtime and
native `.sh` launchers and runs the Windows executable.
This choice is saved per game or as the library-wide default; choose Automatic
for an individual game to override a default that forces Proton. The Windows
executable still gets a picker when several candidates remain.

Changing the launcher updates the controls in that same window. The display is
one choice, each entry saying what happens: native Wayland; native Wayland in
gamescope; X11 in gamescope (private Xwayland); or the host X server. Only
what the game can do is offered — a Windows game does not get Wayland in
gamescope, which Wine's Wayland driver cannot use, a Ren'Py build without
SDL's Wayland driver gets only the X11 entries, and so does a Godot export for
Windows built before 4.3 when it runs on the official Linux runtime — and a
setting it cannot have
opens as what it gets instead. The Proton version and mod loaders are asked for
Windows games only; the NW.js version, whether file names ignore case, what
WebGL runs on, and the save slots and clipboard plugins, for NW.js games only. Kawariki is asked for mkxp-z games.
The .NET runtime and Proton for a program that starts Wine itself are asked for
native programs only; see [Native programs that need .NET, or run Wine
themselves](#native-programs-that-need-net-or-run-wine-themselves).
Turning on **Internet** shows the LAN controls, and **Private hosts file**
the hosts entries; see [Network](#network). **Folders** lists folders the game
can read, one per line, with **Add folder…** to pick one; see [Folders a game
can read](#folders-a-game-can-read).
Choosing gamescope shows resolution and fullscreen controls inline.
Split display also offers **Private X11 backend**: gamescope or satellite.
Save applies all changes together; Cancel or closing the window leaves the
settings untouched.

Each dropdown (launch with, display, X11 backend, Proton version, NW.js
version, file names, WebGL, Kawariki, Proton for a program that starts Wine
itself, gamescope resolution) starts with **Default — …**, naming the value it
stands for. For a game that
is the defaults' value; for the defaults it is the built-in one. Choosing it
removes the setting from the file being saved, so it follows later changes to
the defaults. A dropdown the game's file has no value for starts on Default;
any other choice is saved, even one equal to the defaults. Each scope keeps
its own dropdown choices: switching **Save for** shows the other scope's
settings, and switching back restores the first. A choice left on Default
stays on Default for its own scope, while the defaults show any value their
file already holds. The resolution and
fullscreen switch share `gamescope_args`: with a Default resolution and a
fullscreen choice different from the defaults', the game's file keeps the
defaults' resolution too. With the defaults, **None** and **No override**
already are the built-in values, so those two dropdowns offer no Default.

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
environment variable selects one. Backend changes take effect at the next
launch and keep the sandbox's files; see [A uid of its own](#a-uid-of-its-own).
The unset choice reads **Default — …** with the value it currently stands for
and where that comes from: the defaults, an environment variable, this
sandbox's current uid backend, or the built-in value. The window resolves
variables from its own environment, normally the desktop's; a game started
from a shell with other variables can differ.

**Appearance (all dialogs)** offers **System**, **Light** and **Dark**, with
an immediate preview. Save remembers the choice for preferences, launcher
pickers, error windows and confirmations; Cancel discards the preview.
Appearance is stored separately in `~/.config/sandbox-game/interface` as
`theme=system`, `theme=light` or `theme=dark`, independent of per-game settings
and the **Save for** choice. System follows the desktop's light/dark preference.

**Stop sandboxed game** — right-click the game, as for launching it, to end
its sandbox after a confirmation: `sandbox-game --stop` for a game hung in
fullscreen or one that will not quit, without a terminal.

### From the shell

```sh
sandbox-game [--wayland] [--name NAME] [--mangohud] [--gamescope[=ARGS]]
             [--host-x11|--headless] [--env K=V] [--ro SRC DST] [--ro-folder DIR]
             [--discord MODE] [--discord-app-id ID]
             [--dotnet[=DIR]] [--with-proton[=VER]] [--net [--allow-lan LIST|--lan]]
             [--hosts] [--add-host "ADDR NAME..."] [--hosts-writable]
             [--nwjs-version=VER]
             [--proton[=VER] [--mod-loaders] [--steam] [--hide-tray] [--gamescope-frames]
              |--mkxp[=DIR]|--pgmmv[=DIR]|--renpy[=SDK]|--godot[=RUNTIME]]
             GAMEDIR CMD...
sandbox-game --stop NAME | --stop-all
sandbox-game --list | --reset-install NAME | --remove-prefix NAME | --delete NAME | --list-nwjs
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
| `--wayland` | native Wayland instead of Xwayland. With `--proton` this selects winewayland instead (see below). |
| `--wayland-x11` | Proton's native Wayland game with private X11 for compatible launchers/helpers |
| `--x11-backend=gamescope\|satellite` | with `--wayland-x11`: choose the private X11 backend; gamescope is the default |
| `--x11-exe EXE` | with `--wayland-x11`: an extra executable name or Windows path fragment for the runner's X11 selection |
| `--name NAME` | override the sandbox name, otherwise derived from the folder |
| `--net` | internet access, and only that; see [Network](#network) |
| `--allow-lan LIST` | with `--net`: these LAN addresses or networks after all, optionally only one port or protocol; see [Network](#network) |
| `--lan` | with `--net`: the whole LAN, but still not this machine |
| `--mac-vendor` | with `--net`: a network card address that starts like the host card's; see [Managing sandboxes](#managing-sandboxes) |
| `--hosts` | a private `/etc/hosts`; see [Private hosts file](#private-hosts-file) |
| `--add-host "ADDR NAME..."` | an entry in it, ahead of the host's own; implies `--hosts`, repeatable |
| `--hosts-writable` | the game may edit that file too; it is then kept in the capture folder |
| `--dotnet[=DIR]` | the host's .NET runtime, read-only at `/dotnet` |
| `--with-proton[=VER]` | a Proton install, read-only at `/proton`, for a native program that starts Wine itself |
| `--host-x11` | use the host X server; permits observing/controlling other X clients, mutually exclusive with `--wayland` and `--gamescope` |
| `--headless` | no display sockets, compositor or GPU devices; mutually exclusive with display flags |
| `--mangohud` | the MangoHud overlay. Exporting `MANGOHUD=1` opts in identically. |
| `--hdr` | HDR for games that offer it; see [HDR](#hdr) |
| `--virtual-gpu` | Vulkan through a render server of the launch's own, keeping GPU device nodes out of the game's reach; see [Virtualized GPU](#virtualized-gpu) |
| `--microvm` | run inside a KVM microVM (`libkrun`) with `virtio-gpu` Venus; see [MicroVM](#microvm) |
| `--vm-memory SIZE` | with `--microvm`: guest RAM size (e.g. `16G`, `8192M`; default: half of host RAM) |
| `--vm-cpus N` | with `--microvm`: guest vCPU count (`1..255`; default: host CPUs minus 2) |
| `--gamescope[=ARGS]` | run inside gamescope's nested compositor (default for X11 games); `ARGS` is word-split, so quote the lot |
| `--proton[=VER]` | run `CMD` as a Windows program; the sandbox cwd becomes the `.exe`'s own directory, since games routinely load assets relative to it |
| `--mod-loaders` | with `--proton`: load the mod loader a game ships, such as BepInEx; see [Mods](#mods-bepinex-melonloader-and-other-dll-loaders) |
| `--steam` | with `--proton`: start the program through Proton's `steam.exe`, as Steam does, instead of as a non-Steam program; see [Windows games — Proton](#windows-games--proton) |
| `--hide-tray` | with `--proton`: keep closed the window Wine shows tray icons in; see [Windows games — Proton](#windows-games--proton) |
| `--gamescope-frames` | with `--proton`: keep windows' menu bars under gamescope, which Proton otherwise removes; see [Windows games — Proton](#windows-games--proton) |
| `--mkxp[=DIR]` | run an RGSS game natively under mkxp-z; Kawariki is used when installed and `kawariki=1` |
| `--nwjs-version=VER` | the NW.js build for an RPG Maker MV/MZ game, by the version in its directory name; `NWJS_DIR` still wins |
| `--pgmmv[=DIR]` | run a Pixel Game Maker MV game natively; `CMD` is optional and supplies extra player arguments |
| `--renpy[=SDK]` | run a Ren'Py game released for Windows only natively, on the Linux runtime of the Ren'Py SDK of its version; `CMD` is optional and supplies arguments for the game; see [Ren'Py games released for Windows only](#renpy-games-released-for-windows-only--renpy-sdk) |
| `--godot[=RUNTIME]` | run a Godot game exported for Windows natively, on the official Linux runtime of its exact version; `RUNTIME` is a runtime file or a template folder, and `CMD` is optional and supplies arguments for the game; see [Godot games exported for Windows only](#godot-games-exported-for-windows-only--official-export-templates) |
| `--env K=V` | set a variable inside the sandbox; repeatable, applied last so it wins |
| `--ro SRC DST` | bind something else in read-only |
| `--ro-folder DIR` | let the game read `DIR`, read-only, at the same path; repeatable; see [Folders a game can read](#folders-a-game-can-read) |
| `--discord MODE` | show the game in Discord while it runs: `off`, `detect` or `full`; see [Discord activity](#discord-activity) |
| `--discord-app-id ID` | with `--discord detect` or `--discord full`: a Discord application ID of 17 to 20 digits, for a game Discord does not know; see [Discord activity](#discord-activity) |
| `--print-name` | print the sandbox name for a directory and exit |
| `--list-proton` | list the Proton installs found, newest first |
| `--list-nwjs` | list the NW.js builds found, newest first |
| `--check` | which protections hold on this machine, one line each: the sandbox itself, seccomp and its socket-family filter, Landlock, memory and CPU limits, playback-only sound, GPU render nodes, gamescope, the desktop's Wayland security context, `--net`, NTSYNC, and the 32-bit libraries Proton needs. `!!` marks something a sandbox here goes without (exit status 1), `--` something optional or not available by design |
| `--stop NAME` | end a running sandbox and everything in it (the game, Wine, anything attached); for a game that hangs or holds on to the screen. Names as `sandbox-attach --list` shows them. The launch it ends exits cleanly, so no failure dialog. |
| `--stop-all` | the same, for every running sandbox |
| `--list` | every sandbox: size, time played, when last played, whether running |
| `--reset-install NAME` | discard what the game changed in its install folder; see [Managing sandboxes](#managing-sandboxes) |
| `--remove-prefix NAME` | remove the Windows prefix a game that now runs natively left behind; Godot and Ren'Py saves from it move to where the game now looks, other files games left in it, and the registry when games keep settings there, are kept in `prefix-userdata/`; see [Managing sandboxes](#managing-sandboxes) |
| `--delete NAME` | delete a sandbox, saves and all |

### Keeping games from starting outside the sandbox

Nautilus puts **Run as Program** right above **Scripts** in the right-click
menu, so one misclick on a game's `.sh` or binary starts it with no sandbox
at all. Mounting the folder games are unpacked into with `noexec` takes that
away. Nothing in it can be started directly any more: not binaries, not
`#!` scripts such as Ren'Py's `.sh` and the Python it bundles, not a binary
handed to the dynamic loader, not shared libraries. Nautilus sees the files
as not executable. Sandboxed games are unaffected, because the sandbox shows
the game at `/game` through an overlay of its own, a new mount without
`noexec`.

A bind mount of the folder onto itself does it, with no repartitioning:

```sh
echo '/path/to/Games /path/to/Games none bind,nosuid,nodev,noexec,nofail 0 0' | sudo tee -a /etc/fstab
sudo systemctl daemon-reload
sudo mount /path/to/Games
findmnt -o TARGET,OPTIONS /path/to/Games
```

`findmnt` should list `noexec`. systemd mounts the bind after whatever drive
the folder is on. `nofail` keeps a boot going when that drive is missing,
which would otherwise drop into emergency mode. `nosuid,nodev` are there
because some versions of `mount` clear the drive's own flags when they apply
`noexec` to the bind.

This guards against misclicks; it is not a boundary:

- Interpreters handed a file still run it: `sh game.sh`, `python3 game.py`,
  or a Wine on the host that `.exe` files are associated with.
- Keep mkxp-z, Proton and Steam libraries out of that folder. mkxp-z is bound
  into the sandbox as it is, not through the overlay, so it stays `noexec`
  in there and RPG Maker XP/VX/VX Ace games stop starting.
- It relies on bwrap's own `--overlay`. Where bwrap lacks it and the
  launcher falls back to fuse-overlayfs, start one game to check that it
  still runs.

To run something from the folder outside the sandbox on purpose,
`sudo umount /path/to/Games` lifts the bind until `sudo mount /path/to/Games`
puts it back.

### HDR

HDR has to be on in the desktop's display settings (GNOME: Settings →
Displays → HDR) and in the game's own graphics options. Windows games, and
any game under gamescope, also need **HDR** in the game's preferences
(`--hdr`).

What `--hdr` does depends on the display:

| Display | |
|---|---|
| Native Wayland, split | `DXVK_HDR=1`: DXVK and vkd3d-proton tell a Windows game the screen has HDR. The desktop's compositor offers the HDR colour spaces to the game's Vulkan itself. In split display only the game's window has HDR, not gamescope's launcher windows. |
| Gamescope (the X11 default) | `DXVK_HDR=1`, and gamescope gets `--hdr-enabled`, without which it offers the game no HDR formats and tone-maps it to SDR. Gamescope passes HDR on to the desktop through its colour-management protocol. |
| Host X11 | nothing: X11 has no HDR |

The rest is the driver's: its Vulkan has to offer HDR on Wayland, as RADV on
recent Mesa does. To see what the game is offered, with it running:

```sh
sandbox-attach --exec -- sh -c 'vulkaninfo 2>/dev/null | grep -E "GPU id|HDR10" | sort -u'
```

`COLOR_SPACE_HDR10_ST2084_EXT` listed for a `VK_KHR_wayland_surface` means HDR
reaches the sandbox. Under gamescope the surface is X11, and HDR10 appears
there only with `--hdr-enabled` while the desktop has HDR on. `DXVK_HDR=0` in
`env` turns DXVK's part back off for one game. NW.js, mkxp-z and the PGMMV
player draw SDR only.

### Folders a game can read

A game sees its own folder and nothing else of the user's files. A game
launcher that keeps track of a library, or a game that imports something from
elsewhere, can be given more: **Folders** in the preferences, or
`--ro-folder DIR`, makes each listed folder readable in the sandbox at the
same path as outside, so paths typed into the program or copied from a file
manager mean the same thing inside.

The folders are read-only. A launcher can list, scan and start what is in
them, but it cannot install, update or unpack into them; what it writes goes
into the sandbox's home under `~/game-sandboxes/<name>/home/` as usual.

Some folders cannot be listed:

- the home folder itself, `/` and the folders above the home folder: together
  they are what the sandbox keeps from a game. A folder inside the home folder
  can be listed.
- a hidden folder of the home folder, such as `~/.config`, `~/.local` or
  `~/.ssh`, or anything inside one. That is where programs keep their
  settings, keys and the sockets their agents listen on, and a read-only
  mount does not stop a program from connecting to a socket or writing into
  a named pipe.
- the sandboxes' own files: `~/game-sandboxes`, the preferences and the tools
  folder. One game could otherwise read another's saves and logins.
- a place the sandbox fills with its own files: `/usr`, `/etc`, `/run` (other
  than removable drives under `/run/media`), `/tmp`, `/proc`, `/dev`, `/sys`,
  `/game`, `/tools` and the other folders the runtimes are mounted at.

These rules apply to the path both as written and with symbolic links
followed. A listed folder that is missing at launch, such as one on a drive
that is not plugged in, stops the launch with a message.

The same reasoning applies to what the listed folders contain: a socket or
named pipe in one stays usable from inside the sandbox. Folders of game files
hold none.

Under [a uid of its own](#a-uid-of-its-own) a folder also has to be readable
by others, as a game library usually is. Under its systemd backend a drive
mounted inside a listed folder shows up empty; list the drive's folder as well.

### Discord activity

Discord activity is off by default for each game. It is set in the preferences
window under **Discord**, with **Discord activity** and, when needed,
**Discord application ID**; by hand with `discord=` and `discord_app_id=` in
the preferences file; or for one launch from the shell with `--discord` and
`--discord-app-id`. When it is on, friends on Discord see which game is
played.

With `detect`, a helper belonging to the launcher runs outside the sandbox,
watches the processes of that game, and matches them against the list of
detectable games that Discord and Vesktop use. A match is shown as
"Playing <game>" for as long as the game runs. Mostly Windows games are in
that list. For a game that is not in it, an application ID from Discord's
developer portal can be given; without one, nothing is shown. The list is
downloaded from discord.com at most once a day, and when Vesktop is
installed, the helper can use the copy Vesktop already has instead.

With `full`, a Discord socket is also present inside the sandbox, for native
games that set their own Rich Presence. Only setting the activity passes
through it: sign-in requests and every other Discord command are refused, so
a game cannot ask for access to the account. The game sees a connection with
a fixed anonymous user in place of the account: no account ID, name or avatar
reaches the game. Of an activity, only plain text, timestamps, image keys and
party size pass; buttons and links are dropped, so a game cannot put clickable
links on a profile. Activity updates are limited to five in 20 seconds,
connections to ten in a minute, and application IDs to four in one launch.
Windows games under Proton talk to Discord through a Windows pipe instead, and
need a bridge program inside the Windows prefix for this mode, such as
rpc-bridge. Without such a program, a Windows game still gets the `detect`
activity. Under the systemd backend
(`SANDBOX_SEPARATE_UID=systemd`), `full` behaves as `detect`, with a warning.

This works with Vesktop installed from Flathub, with no `flatpak override`
and no symlink: the helper finds Vesktop's socket in the Flatpak's runtime
folder. Vesktop's own **Rich Presence** setting has to be on. It also works
with Discord itself, native or Flatpak. The game needs no network access for
any of this: the helper and the Discord client talk on the desktop side.

Besides the path a game's process names, the helper looks at what it has
loaded: a Windows game whose anti-cheat hides its name and command line is
still recognised by its own `.exe`, or for Unity games by the `NAME_Data`
folder beside it. The helper writes a line to the game's log when it finds the
sandbox, detects a game, and connects to Discord, and says why when Discord
refuses it. With the game running, this shows what it sees -- the sandbox's
processes, which of them match, and what each Discord socket answers --
without setting anything:

```sh
python3 -I ~/.local/lib/sandbox-game/sandbox-discord-bridge --diagnose --name <name>
```

`sandbox-attach --list` gives the name.

### Virtualized GPU

Normally a game opens the GPU's render node itself, and with it the whole
kernel driver is within its reach. With **Virtualized GPU** in the game's
preferences (`--virtual-gpu`), the game cannot open any GPU device node. Its
Vulkan goes to Mesa's Venus driver, which hands every command to a render
server started for this launch alone, over a Unix socket. In `--wayland` and
`--x11-backend=satellite` launches, no GPU device nodes are mounted in the
sandbox at all; under gamescope, gamescope keeps render-node access in its
outer Landlock domain while the game's inner domain cannot open them. Frames
normally reach the display as GPU buffers, without a copy through the CPU.

It needs Mesa's Venus driver and virglrenderer's server (openSUSE:
`zypper in libvulkan_virtio virglrenderer-test-server`), Landlock ABI 6, and
`./install.sh` for the Xwayland wrapper it uses under gamescope and satellite.
`sandbox-game --check` says whether all of that is there.

What it covers:

- **Vulkan only.** DXVK and vkd3d-proton games are Vulkan underneath, and can
  run this way; see the known problems below.
  OpenGL has no way to the GPU without a render node, so OpenGL programs —
  many launchers, NW.js, mkxp-z, the PGMMV player — draw on the CPU instead.
- **64-bit only.** There is no 32-bit Venus driver, so 32-bit programs draw on
  the CPU. Under Proton, 32-bit DXVK in a WoW64 prefix goes through the 64-bit
  driver and is not affected.
- **Some Vulkan extensions are unavailable or opt-in.** `VK_EXT_descriptor_buffer`
  (used by vkd3d-proton) does not come through Venus on Mesa 26.2;
  `VK_EXT_memory_budget` (used by DXVK and vkd3d-proton) is off by default in
  Mesa's Venus driver and can be enabled per game with `--env VN_DEBUG=mem_budget`
  (`vtest` is preserved automatically). A game that needs an unsupported
  extension may run slower or not start; turn the setting off for it.
- **Direct CPU-to-VRAM BAR mappings are unavailable over vtest.** Without PCI
  BAR / resizable BAR mappings over the socket transport, host-visible GPU
  allocations stage through `dma-buf` exports, which can slow heavy uploads in
  vkd3d-proton.

It is refused with **host X11**, whose X server would hand the game a render
node anyway, with the **systemd separate uid backend**, whose uid cannot reach
the render server, and with `SANDBOX_GPU_CARD=1`. Under gamescope and
satellite, their Xwayland runs without glamor for the same reason: X11
programs inside then draw on the CPU, while Vulkan still reaches the GPU.

In **Native Wayland + private X11 (split)**, the launcher's X11 windows use
that same Xwayland, and without DRI3 a Vulkan program there cannot hand it
GPU buffers: a browser-based launcher then comes up white and repaints only
what it damages. Mesa's software presentation (`MESA_VK_WSI_DEBUG=sw`) works
there, with a copy of each frame through the CPU, which is fine for a
launcher. The sandbox doesn't set it, since that would take the Wayland
game off GPU buffers as well. The runner's X11 driver has to choose it for
its own processes, as the [split-display
runner](https://github.com/nosini/dwproton-nikke-split) does from revision 10. With
another runner, `--env MESA_VK_WSI_DEBUG=sw` brings the launcher back, at the
cost of that copy for the game too.

Known problems, as tested in November 2026 with Mesa 26.2 on an RX 9070 XT:

- **Heavy games run badly.** The overhead is around 0.1 ms per frame in a
  simple test, but every GPU wait is a round trip to the render server over
  its socket. NIKKE (DXVK) played fine. Assassin's Creed Black Flag Resynced
  (vkd3d-proton, 4K) tore and lagged, with its menus below 30 fps. Venus
  inside a virtual machine has a faster transport for this, which the
  sandbox can't use.
- **vkd3d-proton games can freeze in native Wayland.** Without the shared
  fences that a socket can't carry, Venus presents each frame from a thread
  of its own. With vkd3d-proton, Black Flag Resynced stopped on its loading
  screen that way, with nothing busy anywhere. The same game worked in
  gamescope. In native Wayland, `VN_PERF=no_async_present` in the game's
  `env` makes Venus present on the game's own thread instead, which fixed
  the freeze. The sandbox doesn't set it, since it adds a wait to every
  frame for games that don't need it.

So this mode is for games that are light on the GPU, or ones you'd rather
keep from the kernel driver at some cost in speed. Turn it off for a game
that runs badly.

The render server runs in the game's own memory, CPU and task limits, inside a
minimal read-only rootfs of its own, under a dedicated 64-bit seccomp
allowlist and Landlock rules with Unix-socket connection restriction and
signal/abstract-socket scoping: no home folder, no `/tmp`, no desktop sockets,
no network. It still runs under the host user's UID, so a flaw in it that a
game could exploit would run as that account rather than inside the game's
sandbox alone. It ends with the game, and the game with it. Its log is
`~/game-sandboxes/NAME/venus-server.log`, and its shader cache, kept so
pipelines are not compiled again on every launch, is
`~/game-sandboxes/NAME/venus-cache`.

### MicroVM

With **MicroVM with virtual GPU** in the preferences (`isolation=microvm`, CLI
`--microvm`), the game runs inside a KVM microVM driven by `libkrun` rather
than directly on the host kernel. The guest boots the host's own kernel image
(`/usr/lib/modules/$(uname -r)/vmlinuz`) with a minimal cached initramfs built
automatically on demand under `~/.cache/sandbox-game/`.

Key properties:

- **Independent host confinement domains.** The VMM (`sandbox-vm`) and external
  `virgl_render_server` run in separate host `bwrap` + `sandbox-landlock`
  domains (`--unix-connect-only`). The VMM never sees GPU render nodes,
  PipeWire, or desktop sockets; the render server never sees `/dev/kvm`, game
  files, Wine prefixes, or network interfaces.
- **Venus-only `virtio-gpu` with startup verification.** VirGL and DRM native
  contexts are disabled, and a positive startup handshake confirms the external
  render server actually serviced a guest Venus submission before releasing the
  workload. OpenGL inside the guest routes through Zink over Venus.
- **Capture compatibility.** Game files are merged on the host with
  `fuse-overlayfs` and exposed via `virtiofs`. Switching a capture between
  `--microvm` and `bwrap` converts FUSE whiteout/opaque markers automatically
  under the capture lock.
- **Display, audio, attach, and networking.** Display forwarding uses ChromiumOS
  `sommelier` (with guest Xwayland + glamor) over a single host Wayland socket
  (gamescope or direct Wayland security context). Sound bridges only the
  playback-only `sandbox-pulse` server over vsock with shared memory disabled;
  without `sandbox-pulse`, the guest runs silent with a warning. `sandbox-attach`
  (`--list`, `--shell`, `--exec`, `--put`, and Wine tools), `sandbox-game --list`,
  and `sandbox-game --stop` work over a dedicated vsock channel and host-side
  launch records. With `--net`, `libkrun`'s implicit TSI networking remains
  disabled and traffic goes through `passt` inside a host-side policy network
  namespace enforcing the same `pasta` + `ip rule` host-address and LAN blocks
  as `bwrap --net`.
- **Prerequisites.** Needs readable/writable `/dev/kvm`, readable host
  `vmlinuz`, Landlock ABI 6 with Unix-socket filtering, `libkrun1` /
  `libkrun-devel`, `libvirglrenderer1`, `libvulkan_virtio`, `fuse-overlayfs`,
  `passt` (for `--net`), built `microvm/` helpers (`make -C microvm all &&
  ./install.sh`), and `sommelier` (`./microvm/build-sommelier.sh` or
  `/usr/bin/sommelier`). `sandbox-game --check` reports readiness on its
  `microvm` line.
- **Current limitations and performance.** Refused with `--virtual-gpu`,
  `--host-x11`, `--wayland-x11`, `--hosts-writable`, `SANDBOX_GPU_CARD=1`, and
  `SANDBOX_SEPARATE_UID=1|systemd` (including captures carrying a sticky `uid`
  or `managed-uid` backend). Heavy DX12 (`vkd3d-proton`) workloads still hit
  Venus command-stream serialization overhead in `virgl_render_server` (roughly
  half of direct-GPU frame rate in heavy DX12 titles), so this mode is best
  suited for lighter-weight titles or launches where KVM and kernel-driver
  isolation matter more than peak frame rate.

## Attaching to a running game

Cheat Engine, `regedit` and `winetricks` are only useful if they can see the
game — which means the same Wine session, not merely the same prefix on disk.
Launching a second sandbox does not give that: `--unshare-all` hands every
launch its own PID and mount namespace, so the new process cannot see the game's
processes, and Wine's server socket lives in `/tmp/.wine-$UID`, a tmpfs private
to each sandbox. Same prefix, second wineserver, no contact.

`sandbox-attach` has the running sandbox start the program instead. The
first step of every sandbox, `sandbox-landlock`, stays behind for that and
starts what `sandbox-attach` asks for, inside the sandbox, under the same
Landlock rules as the game but in a domain above the game's: from there the
program can read the game's memory, which is Cheat Engine's job, and the game
cannot reach into it. No root is needed.

### Cheat Engine

Unpack a portable Cheat Engine once into the shared tools folder:

```
~/.local/share/sandbox-game/tools/
└── Cheat Engine/
    ├── cheatengine-x86_64.exe
    └── ...
```

Every sandbox started from then on has that folder read-only at `/tools`, so
one copy serves the whole library. Then, with the game running:

```sh
sandbox-attach
```

With no program named, it starts `cheatengine-x86_64.exe` from the tools folder
(or `cheatengine-i386.exe` if that is all there is), searched up to three
levels deep, so the subfolder can be called anything. With one game running it
attaches to that; with several it asks which. In Cheat Engine, open the process
list (the computer icon) and pick the game.

Read-only is deliberate: a game that could write to a folder every sandbox
shares could plant code in a tool that later runs inside every other game's
sandbox. Games started before the folder existed don't have it, and
`sandbox-attach` says to restart them. `SANDBOX_TOOLS_DIR=/path` moves the
folder; set it for `sandbox-game` and `sandbox-attach` alike.

### Anything else

```sh
sandbox-attach --list                       # what is running
sandbox-attach --name witcher3 ~/game-sandboxes/witcher3/home/regedit-fix.exe
sandbox-attach --shell                      # a shell inside, to look around
sandbox-attach --put edited.rpgsave /game/www/save/file1.rpgsave
```

| Option | |
|---|---|
| `--list` | the running sandboxes: name, pid, and whether Proton is in play |
| `--name NAME` | which one to attach to; without it, the only one running, or a menu of them |
| `--shell` | an interactive shell inside, to look around |
| `--exec CMD...` | run a native Linux command inside instead of a Windows one |
| `--put FILE DEST` | write FILE over DEST inside, as the game sees it (into DEST when it is a folder); see below |

Host paths under `~/game-sandboxes/<name>/home/` and the tools folder are
translated to where they appear inside (`$HOME` and `/tools`), so the host
path can be pasted as it is. The capture home is live: anything copied into it shows up in
the running game at once.

The game's folder is not, always. What the game changed in it is kept in
`overlay/rw/`, and the game sees that through an overlay. The kernel's overlay usually
shows a change made straight in `overlay/rw/` at once, but does not promise to;
`fuse-overlayfs`, used by the [subordinate uid backend](#a-uid-of-its-own),
keeps what it has read, so a save copied into `overlay/rw/` while the game runs is not seen until it restarts. `--put` goes through the overlay instead,
as the game does, replacing the file whole; a host path into `overlay/rw/` names the
same file under `/game`:

```sh
sandbox-attach --put ~/edited.rpgsave ~/game-sandboxes/NAME/overlay/rw/www/save/file1.rpgsave
```

Windows programs are started with Proton's own `wine` binary against the live
prefix, deliberately **not** with `proton run` — that verb re-enters prefix
setup, which has no business touching a prefix a game is currently using, and in
practice it exits silently without starting anything.

The attached program is as confined as the game: the same mounts, network,
filter, Landlock rules and memory limits. Under gamescope it shows in
gamescope's window and cannot reach the desktop any more than the game can.
That matters because the game can take it over: through its Wine session
(the game can replace its `wineserver`, and writes the prefix the program
loads DLLs and settings from), or through the terminal of `--shell`. Doing
so gets the game nothing it did not have.

A Windows program is the easiest of these to take over, so it runs a level
below the native ones: still above the game, able to read its memory, but
unable to signal or trace a `--shell`, `--exec` or `--put` running at the
same time, or the part of the sandbox that starts them. Windows programs
share that level with each other, as they share the game's Wine session,
and with the part that starts them: one taken over can stop or end that,
holding up later Windows programs or ending the sandbox, which the game can
do anyway. A native program can still look at everything below it, Windows
programs included.

It starts with the game's environment as the sandbox gave it, plus `TERM`;
a Windows program also takes Proton's run-time settings from `wineserver`. In
split display that includes the desktop's Wayland socket, which the program
may use as the game does.
The `--shell` reads no `.bashrc` or profile. In a terminal, the program gets
a terminal of the sandbox's own, which `sandbox-attach` relays, so the
user's own terminal is never handed to it. Elsewhere it gets `sandbox-attach`'s stdin, stdout
and stderr, except that a terminal never goes in: one handed in could still
be read from once `sandbox-attach` had ended, taking what is typed at the
shell. Output to a terminal goes through a pipe that `sandbox-attach`
relays, so the program sees no terminal there: many programs then hold back
their output until they exit and leave out colours. Input from a terminal
is not passed on at all; the program reads nothing there, and what is typed
stays for the shell. To type input into a program whose output goes
elsewhere, pipe it in: `cat | sandbox-attach --exec -- PROGRAM > out.txt`.
Anything the program leaves running in the background loses its output
once `sandbox-attach` has ended, a second at most after the program: its
writes fail from then on, and a native program is ended by them, as by
closing a terminal. `sandbox-attach` exits with the program's exit status. Games started before this version have nothing to
attach to, and games started before Windows programs got a level of their
own cannot take one; restart them.

CE's kernel-mode features — DBVM, the driver — do not work under Wine;
scanning, pointer maps and speedhack do.

On a distribution with the Yama LSM set to `ptrace_scope=1`, a sibling process
may not ptrace the game, which is how Wine reads its memory. Check with
`sysctl kernel.yama.ptrace_scope`; absent or `0` is what this needs.

## What lands where

```
~/game-sandboxes/<name>/
├── home/       writes to $HOME — configs, saves, whatever it scatters
├── overlay/    the game's overlay: rw/ (writes into the install directory at
│               /game) and work/ (its scratch space)
├── compat/     --proton: the Wine prefix, under pfx/
├── registry-backup/  --proton: the prefix's last whole registry files
├── prefix-userdata/  --remove-prefix: files games left in the removed
│               prefix, laid out as on drive C:
├── mkxp.json   --mkxp: the runtime config, free to edit
├── machine-id  the game's own stand-in for /etc/machine-id
├── mac-address --net: the MAC address of the game's network card
├── mac-address-vendor  the same with --mac-vendor
├── hosts       --hosts-writable: the game's /etc/hosts
├── playtime    one line per launch: when it started, seconds played
└── lastrun.log the last launch's output, from the file manager or the manager
```

A capture that still has `rw/` and `work/` directly in it has them moved
into `overlay/` on its next launch.

In the hidden `.locks/` folder beside them, a file named after each sandbox
lets only one launch, `--delete`, `--reset-install` or `--remove-prefix` use it
at a time. It stays when the sandbox is deleted.

### Managing sandboxes

```sh
sandbox-game --list
NAME                                SIZE    PLAYED  LAST PLAYED      STATE
some-game                           1.2G    3h 12m  2026-09-24 18:10 running
```

`SIZE` is what `du` says, which counts blocks shared between games — Proton
files reflinked on XFS or btrfs — once for each of them.

`--reset-install NAME` is for after updating a game. Everything the game wrote
into its own install folder lives in `overlay/rw/`, and shadows the install beneath it:
left there, an old copy of a file would hide the updated one. This throws `overlay/rw/`
away, and lists what goes first, but keeps anything in it with "save" in its
name, in any case — plenty of engines keep saves inside the install: RPG Maker
MV and MZ in `www/save`, Ren'Py in `game/saves`, RPG Maker XP/VX/VX Ace as
`Save01.rxdata` and the like in the game folder itself. That keeps a little too
much at worst: an updated file that happens to be named so stays hidden, rather
than a save being lost. `home/` and the Wine prefix are left alone.

`--remove-prefix NAME` is for a game that used to run under Proton and now runs
natively: a Windows-only Ren'Py or Godot game once its Linux runtime is
installed, or one whose launcher changed. It removes the leftover `compat/`,
`steam/`, `registry-backup/`, `tray-hidden` marker and any old `proton/` layer,
and keeps `home/`, `overlay/`, the network address and the rest. Before
anything is deleted, Godot saves from the prefix's `AppData\Roaming\Godot` move
to `home/.local/share/godot`, a Godot game's own user folder from
`AppData\Roaming\<folder>` to `home/.local/share/<folder>` (named by the pack
of the game folder the sandbox last ran), and Ren'Py saves from
`AppData\Roaming\RenPy` to `home/.renpy`, where the native game looks. A source
reached through a symbolic link is never followed. A destination that does not
exist or is an empty folder receives the saves; if a destination already holds
data, both folders are named and nothing is removed.

Nothing else a game or the user left in the prefix is deleted. A fresh Proton
prefix has no files at all in `drive_c/users` or `drive_c/ProgramData`, so
every file there, or beside them in `drive_c`, was put there later: saves of
an engine not listed above, settings, screenshots. Such files are kept, with
the folders holding them, in `prefix-userdata/` in the sandbox (then
`prefix-userdata-2/` and so on), laid out as on drive C:, and each folder kept
is named. Temporary files and caches (`Temp`, `D3DSCache`, `INetCache`) and
the Windows system itself in `windows/` and `Program Files/`, with what Proton
writes into `openxr/` and `vrclient/` on every launch, are not kept.

Some games keep their settings and progress in the Windows registry instead:
Unity's `PlayerPrefs` and many visual novels' flags go below
`HKCU\Software\<company>`. When the prefix's `user.reg` has such a key — any
below `HKCU\Software` but Wine's, Microsoft's and Proton's own — it is kept as
`prefix-userdata/user.reg`, and the companies' keys are named. A native build
of the game does not read it, but it is plain text: the values can be looked
up there.

`--delete NAME` removes the whole capture folder; the game's preferences stay.
Both refuse while the game runs, and ask first when run in a terminal.

`mkxp.json` is generated from the runtime's own commented one on first launch,
however that is laid out, with `gameFolder` and the preload scripts added,
and then left alone, so per-game tweaks — a soundfont, RTP paths, `fontSub` —
survive the next start. The one exception is Kawariki's own `preloadScript`
entry, which is added or removed on each launch from the `kawariki` setting;
everything else in the file stays byte for byte as written. A file without a
`preloadScript` array is left alone, with a warning.

The host environment is cleared. The launcher supplies `HOME`, user names, a
fixed `/usr/bin:/bin` search path, private XDG directories, locale/timezone/terminal
settings and the selected display variables. Tokens, session-bus addresses and
loader overrides are not inherited; pass necessary game-specific settings with
`--env KEY=VALUE`. Variables read on the host still work: the runtime
discovery ones (`PROTON_DIR`, `MKXP_DIR`, `KAWARIKI_DIR`, `NWJS_DIR`,
`RENPY_SDK_DIR`, `GODOT_RUNTIME`), `SANDBOX_TOOLS_DIR`,
`SANDBOX_SECCOMP`, `SANDBOX_GPU_CARD`, `SANDBOX_DISPLAY_RELAY` and `SANDBOX_X11_TIMEOUT`, and
`MANGOHUD=1` still selects the overlay.

Under ordinary gamescope mode (the default display, and `--gamescope`) the game never
reaches the desktop's compositor. gamescope supplies a private Xwayland
server, and, with `--wayland`, a Wayland socket of its own. The desktop's
Wayland socket is mounted for gamescope at `/run/host-wayland/wayland-0`, away
from the runtime directory and named only in gamescope's environment, and the
game runs in a Landlock domain of its own below gamescope. From there it may
connect to Unix sockets only where it may write — sound, gamescope's own
sockets, X11 — not to that one; and it can neither ptrace gamescope nor take
its descriptors, to use gamescope's connections instead. So a game cannot go
around gamescope to the desktop: it gets a window, input while it has focus,
and whatever gamescope passes on. The socket restriction needs a kernel whose
Landlock can restrict connecting to sockets (7.2 can; `sandbox-game --check`
says); on an older one the launch warns and goes ahead.

Native `--wayland` without gamescope gives the game access to the desktop's
compositor. The taskbar relay leaves the original socket available inside
the sandbox and provides no additional isolation. This mode
exposes no host X socket or cookie, including for Proton: builds lacking
winewayland must use gamescope instead.
`--wayland-x11` explicitly combines direct desktop Wayland access with
gamescope's private X11. Its inner Landlock domain permits connecting to the
desktop's Wayland socket, and nothing else in the folder that holds it, while
still preventing access to gamescope's processes and descriptors. The host X server remains unavailable.
With `--x11-backend=satellite`, satellite and its Xwayland run above that same
inner domain. Their internal Wayland socket is in a separate directory where
the game has no permission to connect, on kernels supporting the Unix-socket
restriction. Satellite bridges clipboard selections and forwards Wayland
interfaces; this is not a claim of equivalent desktop isolation to gamescope.

Where the desktop's compositor supports Wayland security contexts
(`security-context-v1`: KDE Plasma's KWin does, GNOME's Mutter does not), the
sandbox never gets the desktop's own Wayland socket. The launcher asks the
compositor for a socket of the sandbox's own and mounts that in its place, for
gamescope, satellite and `--wayland` games alike. The compositor marks every
connection made through it as sandboxed: KWin then withholds managing other
windows, fake input, screencasts, reading the clipboard in the background and
making further security contexts, and names the sandbox's windows
`sandbox-game-NAME` whatever they call themselves (see the taskbar entries
under [Manage the library](#manage-the-library)). The socket lives in a folder
of its own in the runtime directory, and the compositor stops accepting
connections on it when the launch ends. Nothing needs setting up: a compositor
without security contexts leaves things as they were, and one that has them
but refuses to make one gets a warning and the desktop's socket.
`sandbox-game --check` says which this desktop is.
`--host-x11` exposes the host X socket and cookie and does not expose Wayland.
`--headless` exposes neither. No session D-Bus socket is provided. Without it,
GTK cannot read the desktop's settings, so one is passed in: GNOME's title-bar
button layout, read at launch and given to the game read-only through GLib's
keyfile backend, so that title bars GTK draws — NW.js on Wayland, SDL games
using libdecor — have minimize and maximize where the desktop does.

`/dev` and its shared memory are private. Graphical modes expose GPU devices
only: the render nodes (`/dev/dri/renderD*`) and any NVIDIA device nodes.
Drawing — Vulkan, OpenGL, Wine — goes through the render nodes; the card nodes
beside them add modesetting, and with it a good deal more of the graphics
driver, for a game to aim at. With `--wayland` they are not there at all. Under
gamescope they are, because nested gamescope refuses to start unless the driver
reports a card node, and it only does when one exists — but nothing in nested
mode opens it, and Landlock refuses anyone who tries. Should a game turn out to
need one itself, `SANDBOX_GPU_CARD=1` hands over all of `/dev/dri`, usable, for
that launch. Host input, camera, sound and
terminal devices are not exposed; controllers requiring raw device access are
currently unavailable. Sound goes through a Pulse socket; see [Sound](#sound).
`~/.config/MangoHud` is mounted read-only under `--mangohud`.

`/proc` comes from the host, and of `/sys` the part that describes
devices (`block`, `bus`, `class`, `dev`, `devices`: where drivers, Mesa, SDL
and Wine find GPUs, CPUs, input and sensors), as under Flatpak. Not the
cgroup tree in `/sys/fs/cgroup`, which names every app and service running on
the desktop, nor the loaded kernel modules, kernel or firmware.

`/etc` is the sandbox's own, read-only, holding only what games and their
runtimes read from the host's: the dynamic loader's configuration,
`alternatives`, `os-release`, the time zone, fonts, CA certificates and the TLS
libraries' settings, the graphics drivers' registries (`vulkan`, `glvnd`, `egl`,
`OpenCL`, `drirc`, `nvidia`), ALSA's and OpenAL's settings, udev's for
controller detection, and the Java, Mono and .NET configuration of the
distribution's runtimes. The full list is `ETC_KEEP` in `src/sandbox-game`.
Everything else there — the host's accounts, `fstab`, SSH host keys, and the
configuration of everything else installed, now and later — is absent.
`passwd` and `group` hold only root, nobody and the player (without the real
name the host's entry may carry), and `nsswitch.conf` looks up in those files
and DNS alone. `hosts` is the host's (see [Private hosts file](#private-hosts-file)),
`resolv.conf` points at the network's forwarder under `--net` and is absent
without it. A link into `/usr` stays a link; one that leads elsewhere brings
only its target. A game that needs something more from the host's `/etc` can be
given it with `--ro /etc/NAME /etc/NAME`. Should building this `/etc` fail,
the game does not start: there is no falling back to the host's.

All of it comes minus what identifies the machine. Each game gets a `machine-id` of its own (which engines such as Unity
turn into a device ID), stable across launches; the hostname is `localhost`
and the boot ID is fresh every launch. MAC addresses, disk, NVMe, USB and
battery serials, controller Bluetooth addresses, monitor EDIDs (which carry
the monitor's serial number), Thunderbolt device IDs, LUKS and LVM volume
UUIDs, the kernel command line (which tends to name the root filesystem by
UUID) and the loaded module list read as empty. A game that had already run before this existed keeps
seeing the real machine-id, in case it keyed its saves to it; delete its
`machine-id` file to give it a fresh one.

With `--net`, the game's network card has a MAC address of its own, made up
at random the first time and kept in `mac-address`, so it never shows the real
card's. It stays the same between launches: launchers that tie a saved login
to the device would otherwise log the player out every time.

Such a made-up address is marked as locally administered, as the addresses of
virtual machines are, which a game could take as a sign of one. **Network card
address with the host card's manufacturer prefix** in the preferences
(`mac_vendor=1`, or `--mac-vendor`) gives the game an address that starts like
the host card's, with the rest still made up and kept in
`mac-address-vendor`. That tells the game who made the host's card, which it
shares with every other card of that make, but not which card it is. The
address never reaches the local network in either case.

## Network

Off by default. `--net`, or **Internet** in the preferences dialog, gives a game
the internet and nothing else, unless it is [allowed to reach the
LAN](#letting-a-game-reach-the-lan):

- It keeps its own network namespace. `pasta` connects that to the internet
  from outside, through ordinary sockets of the user's; no port on this machine is
  forwarded in, and nothing comes in from outside.
- Routing rules refuse IPv4's private, shared and link-local space, IPv6's
  private (`fc00::/7`) and link-local space, multicast and broadcast, every
  address this machine has, and the whole network behind each network card,
  IPv6 prefixes included: each card's own networks and those it has a route
  to directly. So neither the LAN, the router's admin page nor a service
  listening on this machine is reachable.
  The game cannot lift them: they sit in a namespace it has no privileges
  over. Tunnels (a VPN, a proxy in tun mode such as mihomo) are left open
  beyond this machine's own address on them, since what lies behind one is
  the internet. A fake-IP proxy that hands out private IPv6 addresses for
  ordinary sites (mihomo's `fake-ip-range6`) needs that range let through:
  `--allow-lan fdfe:dcba:9876::/64`, say, or the same in the preferences.
- The CA certificates are mounted too, wherever the distribution keeps them,
  so HTTPS can be verified.
- DNS goes to `169.254.1.1`, which `pasta` forwards to the host's usual resolver —
  whether that is `127.0.0.53` or the router. Only DNS gets through to that
  address. That resolver, the first IPv4 nameserver in `/etc/resolv.conf`, is
  also named on `pasta`'s command line (`--dns-host`), so a proxy that routes
  by process can tell which game a lookup came from.
- The sandbox waits for all of that before the game starts, and if any step
  fails the game does not start at all.

`pasta` runs from a copy named after the game — `<name>-pasta`, or
`<name>-pasta.avx2` on CPUs that run its AVX2 build, which is most — kept in
`$XDG_RUNTIME_DIR/sandbox-game/`. A proxy that routes by process can tell games
apart by it; mihomo goes by the executable's file name, so for example:

```yaml
rules:
  - PROCESS-NAME,some-game-pasta.avx2,DIRECT          # one game
  - PROCESS-NAME-REGEX,-pasta(\.avx2)?$,SandboxProxy  # every other sandboxed game
```

`<name>` is the sandbox name, as `sandbox-attach --list` shows it. The copies
are left in place between launches, so a rule never meets a running `pasta`
whose file has gone (`... (deleted)`); they go at logout with the rest of the
runtime directory.

Unlike the game itself — which is already confined by bubblewrap, Landlock and
seccomp — `pasta` runs outside the sandbox on the host, directly handling raw
network traffic from the untrusted game namespace. On SELinux systems
(openSUSE, Fedora), `passt`'s own policy normally confines the packaged `pasta`
binary, but copying it into `$XDG_RUNTIME_DIR/sandbox-game/` for per-game names
loses that executable label and leaves the copies running unconfined with full
access to the user's files. Giving `pasta` its own domain also keeps confined
host tools narrow: for example, `hardened-proxy-service`'s SELinux policy for
`socketowner`'s Wine observer (below) only needs to read `/proc/<pid>/cmdline`
of `sandbox_pasta_t` to learn `--dns-forward` and `--dns-host`, instead of
having to read command lines from every `unconfined_t` process in the user's
session. Nothing else in the sandbox needs a dedicated SELinux domain for these
reasons: the rest either runs inside the sandbox already or does not process
untrusted traffic from the game. This project's optional policy module restores
and tightens confinement for those `pasta` copies under `sandbox_pasta_t`,
allowing only what `pasta` does for a sandbox: none of the user's files opened
apart from its pid file, no programs run, no listening sockets. To load it,
from a checkout:

```sh
sudo ./install.sh --selinux
```

It needs `checkmodule`, `semodule_package` and `semodule` (openSUSE:
`checkpolicy` and `policycoreutils`), not the policy development files.
From then on `sandbox-game` labels each game's copies `sandbox_pasta_exec_t`
when it launches the game, and `sandbox-game --check` shows the domain on its
`pasta-domain` line. `sudo ./install.sh --uninstall-selinux` removes the module;
it refuses while a game started with `--net` is running. See
[`selinux/`](selinux/README.md) for what the domain allows and why.

Because the host proxy only sees `pasta`'s executable, process-name rules apply
to the whole sandbox, including launchers and helpers; upstream mihomo (like
other host proxies) cannot tell individual Windows programs inside Proton
apart. When per-`.exe` rules are needed, an optional companion setup pairs two
separate projects maintained alongside this one:
[socketowner](https://github.com/nosini/socketowner)'s
[Wine observer](https://github.com/nosini/socketowner/blob/main/wine/README.md)
tracks which Windows program opened each connection through the sandbox's
`pasta` without changes to Wine, and a
[mihomo fork with socketowner support](https://github.com/nosini/mihomo/blob/main/docs/socketowner.md)
adds `WINE-PROCESS-NAME` and `WINE-PROCESS-PATH` rules (and their `-REGEX` and
`-WILDCARD` forms) that match against those lookups. The observer has to be
running on the host before the game starts, by hand or through the unit in
[hardened-proxy-service](https://github.com/nosini/hardened-proxy-service)
(under its SELinux policy, `sudo ./install.sh --selinux` above is required so
the observer can read `pasta`'s command line for DNS attribution). For example,
to let one program out and refuse the rest of the sandbox:

```yaml
rules:
  - AND,((PROCESS-NAME-REGEX,^some-game-pasta(\.avx2)?$),(WINE-PROCESS-NAME,game.exe)),DIRECT
  - WINE-PROCESS-NAME,updater.exe,REJECT
  - PROCESS-NAME-REGEX,^some-game-pasta(\.avx2)?$,REJECT
```

A connection the observer cannot attribute matches no `WINE-*` rule, so it
falls through to the sandbox-wide rule after them; a rule refusing a Windows
program has to come before any broader rule for the same pasta.

What it does not do: stop the game talking to whatever it likes on the
internet, or sending off what it can read — its own capture folder and the
hardware details listed above, less the identifiers already hidden. Give it to
games that need it, not by default.

### Letting a game reach the LAN

Some games need one machine on the LAN, such as a self-hosted game server. With
the internet on, **LAN addresses allowed anyway** in the preferences, or
`--allow-lan`, opens just those. Separate the entries with commas or spaces:

```
10.0.50.105:443            one address, one port (TCP and UDP)
10.0.50.105:443/tcp        the same, TCP only
192.168.1.0/24             a whole network, every port
10.0.0.5:27015-27030/udp   a range of ports
[fd00::5]:443              IPv6; brackets when a port follows
```

Everything else on the LAN stays refused, including other ports on the same
machine. **The whole LAN too**, or `--lan`, lifts the refusal for all of it.
Off by default, and like the list it only applies with the internet on.

Neither reaches this machine itself, even by name. Its interface addresses
stay blocked even when an allowed address or network includes them.

### Private hosts file

**Private hosts file** in the preferences, or `--hosts`, gives the game its own
`/etc/hosts`: the host's, with conflicting names removed and the listed entries
added in front of it, one per line, as in a hosts file:

```
10.0.50.105 lobby.example.com login.example.com
255.255.221.21 telemetry.example.com
```

Names resolve through that file before DNS, so this redirects them for the game
alone. Other programs, including another copy of the same game running outside
the sandbox, still reach the real servers. The host's own `/etc/hosts` is never
changed.

The file is read-only and made afresh on every launch, unless **The game may
edit its hosts file too** (`--hosts-writable`) is on. Then it is kept as
`~/game-sandboxes/<name>/hosts`, and what the game writes there stays. Only the
block holding the listed entries is rewritten on later launches, and any conflicting
names elsewhere in the file are removed, preserving unrelated aliases. Some
programs edit `/etc/hosts` through `pkexec`, which cannot work in a sandbox.
With this switch on, `pkexec` runs the command as it is, without extra
privileges, and the edit goes into the game's own file. Delete that file to
start again from the host's.

## Sound

By default a game gets the desktop's own PipeWire and Pulse sockets, and with
them everything a sound server client can do: record every microphone and
everything playing (a "Monitor of …" source), change volumes, and **load Pulse
modules**, which pipewire-pulse runs with its own rights outside the sandbox.
`module-rtp-send`, `module-tunnel-sink` or `module-roc-sink` would carry audio —
or anything encoded as audio — to any address on the network, from a game that
has none; `module-native-protocol-tcp` would open the sound server to the LAN.

`./install.sh --restrict-audio` needs PipeWire 1.6.6 or later. Before that
version a Pulse client can overwrite its `pipewire.client.access` property
(CVE-2026-5674), which bypasses the `sandbox-game` access class and every rule
below. `install.sh --restrict-audio` warns while still installing it, since no
restriction would be worse, and `sandbox-game --check` reports the running
version.

`./install.sh --restrict-audio` makes it playback only:

- **A sound server of the games' own.** A second pipewire-pulse,
  `sandbox-pulse.service`, with one socket and module loading switched off —
  that switch only exists for a whole server, and the desktop's may want it.
  Everything connecting to it gets an access class of its own,
  `sandbox-game`. The game gets this socket alone, where Pulse clients look
  for one, and no PipeWire socket.
- **Nothing to record, nothing of others to see.** A game sees the outputs,
  the default-device setting and its own streams, and nothing else: no source
  or microphone, no monitor of a sink, no link factory, and none of other
  applications' streams and clients, whose titles (browser tabs, videos),
  program names and PIDs it could otherwise list. A script
  (`sandbox-access.lua`) sets that up, since a game's own objects need a
  callback that the configuration cannot express. Hiding alone would not do:
  WirePlumber links a recording stream to the default source on the client's
  behalf, with its own rights. So a hook
  (`deny-restricted-capture.lua`) refuses a game's recording streams outright,
  failing them at once as if there were no microphone. Both scripts are
  loaded as required: if one ever fails to load, WirePlumber does not start,
  rather than games quietly regaining the microphone.

Playback is unaffected for anything that speaks Pulse: SDL, OpenAL (mkxp-z),
Wine and Proton, Chromium (NW.js), FMOD. A game that talks to ALSA and nothing
else stays silent — ALSA's default goes through the PipeWire socket, and
openSUSE's `alsa-plugins-pulse` conflicts with `pipewire-alsa`. Nothing else is
affected: the rules match the `sandbox-game` class alone, and what WirePlumber
allows any other client — the stock `restricted` class included — is left as
it was.

The server also leaves the title (`media.name`) off every game stream.
WirePlumber remembers which device each stream was moved to by the stream's
title where it has no application name — and the nodes pipewire-pulse makes
have none by the time it looks. NW.js titles its stream "Playback", as every
Chromium browser does, so moving the game moved the browsers with it. Without a
title, WirePlumber keys the game by its node name: for NW.js the game's folder
name, so each game remembers its own device. Mixers show such a stream by its
application name alone.

One channel stays open on current PipeWire: the Pulse sample cache
(`pactl upload-sample`, `play-sample`, `list samples`) is a single store for the
whole server, outside WirePlumber's permissions. Games sharing `sandbox-pulse`,
one without network and one with included, can leave data there for each other,
and it stays until the server restarts. `sandbox-pulse.conf` sets
`pulse.max-sample-cache = 0`, which refuses every upload, but PipeWire 1.6.11
and earlier ignore that setting. Until a release has it, restarting the server
clears the cache:

```sh
systemctl --user restart sandbox-pulse.service
```

What goes where: `~/.config/pipewire/sandbox-pulse.conf`,
`~/.config/systemd/user/sandbox-pulse.service`,
`~/.config/wireplumber/wireplumber.conf.d/60-sandbox-audio.conf`, and
`deny-restricted-capture.lua` and `sandbox-access.lua` in
`~/.local/share/wireplumber/scripts/sandbox-game/`, all from `audio/` in this
repository. Without the server running, games fall
back to the desktop's sockets, with a warning in the launch log.

## Kernel attack surface and resource limits

**No nested user namespaces.** `bwrap --disable-userns` stops the game from
creating a user namespace of its own. Unprivileged user namespaces are among
the most commonly exploited ways into the kernel: inside one, a process holds
every capability, which puts netfilter, mounts and much else in reach. bwrap
checks that the door is shut before it starts the game.

**A seccomp filter**, compiled by `sandbox-seccomp` on every launch and handed
to bwrap. It starts from Flatpak's denylist, which Steam, Proton and Chromium
already run under, and adds what podman's default blocks that a game has no use
for: `bpf`, `perf_event_open`, `io_uring_*`, kernel-mode `userfaultfd`, the
kernel keyring, new-style mount calls, and namespace creation as a second lock
behind `--disable-userns`. Both the 64-bit and the i386 syscall tables are covered,
since 64-bit code can make 32-bit syscalls too. `sandbox-seccomp` holds the
list and the reasons behind it. The launcher refuses to start if the filter
cannot be built.

Sockets come only in the families games use: local, IPv4, IPv6 and netlink,
as under Flatpak. The rest (`AF_ALG`, `AF_VSOCK`, `AF_TIPC`, Bluetooth, CAN and
two dozen more) are rarely used kernel code, loaded on demand for anyone
who asks, with a long record of exploitable bugs; they fail with
`EAFNOSUPPORT`. On i386, sockets can also be made through `socketcall()`,
which hides the family from the filter, so that route has to be closed for
the rest to mean anything — and it can only be where the system's 32-bit
glibc does not use it. `sandbox-seccomp` reads the kernel version each
installed 32-bit glibc was built for: 4.3 or newer (openSUSE) makes sockets
through the direct syscall, and the families are filtered; 3.2 (Fedora,
Debian, Arch) makes every socket through `socketcall()`, and they are not.
A 32-bit program shipping an old glibc of its own cannot open any socket
where the filter is on, its display included.

If a game breaks and the filter is a suspect, choose **Seccomp mode → Log
only** in its preferences, or run it once from the shell with
`SANDBOX_SECCOMP=log` when no saved mode overrides it: every rule then logs
instead of blocking. With auditd running, count the hits with

```sh
sudo ausearch -m SECCOMP -ts recent | grep -o 'arch=[0-9a-f]* syscall=[0-9]*' | sort | uniq -c
```

(without auditd they go to the kernel log, `journalctl -k`). `arch=c000003e`
is 64-bit and `arch=40000003` 32-bit, and the two number syscalls differently;
`ausyscall N` (from the audit package) or `ausyscall i386 N` names them.
`clone3` is left out of the log: glibc tries it for every thread and falls
back to `clone`, and its hits would bury everything else. Expect `clone` from
a `bwrap` under gamescope too — its image loader trying to sandbox itself.
Where the audit rules begin with `-a never,task`, as openSUSE's do, no hits
were recorded at all in testing, by auditd or the kernel log; `strace -f`
inside the sandbox, run through `sandbox-attach --exec` or as the game's
command, shows the refused calls instead.

**An allowlist.** **Seccomp filter → Allowlist**, or
`SANDBOX_SECCOMP_POLICY=allowlist` when no saved policy overrides it, adds a
second stage to the filter: after the denylist, every syscall a game is not
known to need is refused with `ENOSYS`, the error programs take to mean "this
kernel is too old" and work around. A syscall added to the kernel later, or
one nobody thought to block, is then refused too. Everything the denylist
does still holds, with the same errors, on both the 64-bit and the 32-bit
syscall tables. On top of it, `setns`, `chroot`, Linux AIO, POSIX message
queues, `fanotify` and the other calls listed in `src/security/sandbox-seccomp` are
refused, and `personality()` can only ask, or ask for plain or 32-bit Linux.
Programs brought in with `sandbox-attach` get the filter the game was
started with, whatever their own environment says. An unknown value in the
variable stops the launch, as does a libseccomp too old to know the Landlock
calls; neither falls back to the default. With `SANDBOX_SECCOMP=log` as well,
what the allowlist would refuse is logged instead.

It is opt-in, and the denylist alone stays the default. It has run the test
suite, the system's Wine (64- and 32-bit), 32-bit programs, threads, child
processes, sockets and networking, and `sandbox-attach`, but not Proton, a GPU,
real sound or actual games. [docs/seccomp-allowlist.md](docs/seccomp-allowlist.md) records what
was covered and how the list was chosen. If a game fails under it and works
without it, that is worth a report.

**Landlock.** The mounts decide what a game can reach; Landlock then holds it
to the same from inside, a second lock on the same door. `sandbox-landlock`
runs as the first step of the game's command, restricts itself to the
sandbox's own mount plan — writable mounts read-write, read-only ones
read-only, the root for listing only, taken from the `bwrap` arguments so the
two cannot drift — and then starts the game, which inherits that along with
everything it starts. Where the kernel supports it (Landlock ABI 6), signals
and abstract Unix sockets are scoped to the game's own processes as well. What
this adds is refusal of anything that reaches past the mounts anyway: a file
descriptor from outside, reopened through `/proc/self/fd/N`, or a slip in the
mount plan. The one such file allowed is the game's own output: `echo … >/dev/stderr`
reopens the launch log or the terminal that way, so whatever stdin, stdout
and stderr point at stays open to it, no further than each descriptor goes:
read only if it was opened for reading, written only if for writing — the
log is written, never read back — and no ioctls on a terminal reopened so.
`/dev/console`, where bwrap puts the terminal a game was started from, gets
no rule of its own. On a kernel without Landlock the game starts regardless, with a
warning — unless it requires Landlock (see [Required protections](#required-protections)).

Stray descriptors are also simply closed, whatever their number: only stdin,
stdout and stderr are passed into the sandbox, so a file or directory left
open by whatever started `sandbox-game` never gets there at all — neither to
be reopened nor to be read through as it is, which Landlock would not stop.
`sandbox-attach` passes in nothing but those three either.

What `sandbox-attach` brings in runs under the same rules, in a domain
above the game's: `sandbox-landlock` restricts itself and stays behind to
start native programs; a second copy, forked from it, restricts itself once
more and stays behind to start Windows programs; and the game, started from
that, restricts itself a third time. Landlock lets a process ptrace or signal
one in its own domain or below, never above, so attached programs can read
the game's memory as Cheat Engine must, and the game cannot read or signal
them. A Windows program, which the game can take over through Wine, cannot
reach the native programs or the starter above it either. Only a process
outside the sandbox can ask: the request comes through one of two sockets on
the sandbox's root that no rule lets the game remove or replace, and is turned
away unless it comes from outside the sandbox's PID namespace.

**Memory, CPU and task limits.** The sandbox runs in a transient systemd
scope, `sandbox-game-<name>-<pid>.scope`, capped at 80% of RAM, 4096 tasks,
and all but one core's worth of CPU time. That turns a leak or a fork bomb
into a dead game instead of a frozen desktop, leaves the rest of the desktop
a core however hard the game (or a miner hidden in it) works, and gives the user a
handle on it:

```sh
systemctl --user list-units 'sandbox-game-*'
systemctl --user status sandbox-game-<name>-<pid>.scope   # memory, CPU and task use
```

The memory and CPU limits need those controllers delegated to the systemd
user manager, as upstream systemd does and Fedora and Arch leave it. openSUSE
does not: it empties `Delegate=` in `user@.service` for performance reasons, and
the limits are then accepted and never applied. `sandbox-game` checks that each
limit is actually in force in a trial scope, not just accepted, and says at
launch which limits are missing. To have them:

```sh
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nDelegate=pids memory cpu\n' | sudo tee /etc/systemd/system/user@.service.d/zz-delegate.conf
sudo systemctl daemon-reload     # then log out and back in
```

To end a sandbox, `sandbox-game --stop NAME` is simpler and works without
systemd too.

What `sandbox-attach` brings in runs under the same filter, and in the same
scope when there is one.

RPG Maker MV/MZ runs with Chromium's own sandbox switched off (`--no-sandbox`).
It gives up nothing: Chromium builds that sandbox from the user namespaces
forbidden here, and a page with Node.js in it could not be sandboxed anyway,
since it can open files and start programs. NW.js 0.110 runs the same without
the flag — none of its processes carry a seccomp filter beyond this one — so
it is passed only so that no build goes looking for a setuid helper.

### Required protections

Where a protection cannot be had — no Landlock in the kernel, no memory
controller delegated, no playback-only sound server — a game normally starts
anyway, with a warning. A game can instead *require* protections, and is then
refused, with what is missing and what would help, before anything of it
runs. The preferences window has a switch for each (**Required protections**),
`require=` in the [preferences file](#preferences-file-format) holds them, and
`--require LIST` adds to them for one launch:

| Requirement | The game cannot … | Needs |
|---|---|---|
| `landlock` | reach past its mounts | Landlock in the kernel |
| `scoped` | signal, or connect to abstract sockets of, anything outside its own Landlock domain | Landlock ABI 6 (Linux 6.12) |
| `private-display` | reach the desktop's display server | a private display (the default gamescope, or `--headless`), not `--host-x11`, plain `--wayland` or split display; and a kernel whose Landlock can restrict connecting to sockets |
| `limits` | take more than 80% of memory, all cores or 4096 tasks | the memory, CPU and pids controllers delegated to the user manager, each limit verified in force |
| `audio` | record, or load sound server modules | `./install.sh --restrict-audio`; under a uid of its own no sound at all also qualifies |
| `seccomp` | make the calls the filter blocks | not `SANDBOX_SECCOMP=log` |

`all` stands for all of them. A game's own `require=` replaces the defaults'
as every key does — `require=` with nothing after it is how one game is let off
what the defaults require — and `--require` only ever adds: relaxing a
requirement takes a change to the saved preferences. The requirements are
checked before anything is mounted, and again where each protection is put in
place: `sandbox-landlock` refuses to start the game when the kernel cannot
do what is required, rather than warn. They hold however the game is started
— the manager, the file manager, a shortcut, an installer, the shell — since
`sandbox-game` reads them itself, and what `sandbox-attach` brings in runs
inside the same Landlock domain, seccomp filter and scope. `sandbox-game
--check` lists the defaults' requirements and every game's own, and says what
this machine cannot meet; what a launch's own display or sound settings
contradict is said when it is started. It also compiles each game's selected
seccomp policy. Invalid saved settings are reported separately from unavailable
protections.

## A uid of its own

Everything above runs the game as the desktop user. Its own mounts, process
list and network, Landlock and the seccomp filter keep it from that user's
files and desktop, but to the kernel it is still that user. If one of those
layers slips, the game is the user: any file of theirs it can name is open to
it, and so is anything that trusts their uid — the session bus, the systemd
user manager, ssh-agent, the full PipeWire socket.

With `SANDBOX_SEPARATE_UID=1` each sandbox runs as a user of its own instead,
much as Android gives each app one: a subordinate uid from the user's range in
`/etc/subuid`, the same mechanism rootless Podman uses, and a different one
for every sandbox. The game still sees its usual uid, but on the system its
processes and files belong to a uid that owns nothing else. A slip in the
other layers then meets ordinary file permissions that are not the user's, and
services that check who is calling turn it away. Two sandboxes cannot read
each other's files either.

No setuid program of this project's is involved. `newuidmap` and `newgidmap`
(from shadow, which distributions ship setuid for rootless containers) set up
the uid. The user's files are not changed to let the sandbox in: the home
folder stays as closed to that uid as its permissions make it.

### Setting it up

1. A subordinate range for the user of at least 50,100 ids. Most
   distributions give every new user 65,536:

   ```sh
   grep "^$USER:" /etc/subuid /etc/subgid
   ```

   With no line for the user in either file:

   ```sh
   sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 "$USER"
   ```

2. The GPU. Render nodes are usually open to the group `render` and to the
   logged-in user, and a sandbox's uid is neither. List the group for the user
   as well, and the sandbox gets it:

   ```sh
   g="$(stat -c %g /dev/dri/renderD128)"
   sudo usermod --add-subgids "$g-$g" "$USER"
   ```

   Without this line the game starts, but software rendering is all it gets.

3. In the manager's **Settings**, or Nautilus' **Sandbox game preferences**,
   choose **Separate uid backend → Subordinate uid**. Save for this game or
   all games' defaults. **Systemd** selects the other backend described below,
   which needs its own administrator setup instead of steps 1 and 2 above.
   **None** turns a separate uid off, giving its files back to the user.

   With no saved choice, the environment can select it for one launch:

   ```sh
   SANDBOX_SEPARATE_UID=1 sandbox-game ~/Games/SomeGame /game/start.sh
   ```

   or for launches after logging in again, Nautilus and the manager included,
   where no saved choice overrides it:

   ```sh
   mkdir -p ~/.config/environment.d
   echo SANDBOX_SEPARATE_UID=1 > ~/.config/environment.d/sandbox-game.conf
   ```

   A sandbox that has run this way keeps doing so, also when started from
   somewhere the variable does not reach. Choosing **None** in its preferences,
   or `SANDBOX_SEPARATE_UID=0` with no saved choice, turns it off again for that
   sandbox: it then runs as the user, and its files are given back to them.

It also needs `nsenter` (util-linux), `setfacl` (`acl`) and `fuse-overlayfs`.

### What changes

- A capture's `home/`, `overlay/rw/` and Wine prefix belong to the sandbox's user:
  `ls -l` shows a number such as `150001` as their owner, and a `+` for the
  ACL entries that let the user read and change them all the same, also while
  the game runs. What either of them makes in there gets those entries too, so
  a save can be edited, or put there, as anywhere else. The game
  runs with umask 002 for that: the group the files get is the sandbox's own.

  `home/` and the prefix are live: the game sees a change there at once. A
  change made straight in `overlay/rw/` while the game runs it may not see before it
  restarts, as `fuse-overlayfs` keeps what it has read; `sandbox-attach --put`
  (see [Attaching to a running game](#attaching-to-a-running-game)) makes one
  it does. A file *moved* in from elsewhere keeps its own permissions,
  which the game can read but not change in place; copy it in instead, or it
  is handed over at the next launch. For anything else,
  **Separate uid backend → None** gives the files back on the next launch
  (`SANDBOX_SEPARATE_UID=0` also does, with no saved choice), or run a command as
  the owner of both the user and the sandbox:

  ```sh
  ~/.local/lib/sandbox-game/sandbox-uid run ~/game-sandboxes/NAME -- rm ~/game-sandboxes/NAME/home/some-file
  ```

- The game's own folder and Proton's are shown through `fuse-overlayfs`
  rather than the kernel's overlay, which cannot copy up a file that belongs
  to the user for a uid that is not theirs. Reading game files is slower through it.
  The `fuse-overlayfs` process runs as the sandbox's user, with no network,
  but outside the seccomp filter and Landlock.
- The desktop's Wayland socket and the playback-only sound server are opened
  to the sandboxes with an ACL entry for one group that all of them share.
  With `--host-x11`, the desktop's X11 socket is opened to that sandbox
  alone, and closed again when the game ends.
  The desktop's full PipeWire and Pulse sockets are not bound in at all:
  without `install.sh --restrict-audio` the game has no sound.

### Rough edges

- `/dev/ntsync` is usually open only to the logged-in user. Proton falls back
  to its other synchronisation without it.
- A `--stop` in the first moment of a launch, before the game is running,
  does not see the sandbox yet.
- The game's folder has to be readable to other users: the sandbox's user
  is one of them. A folder open to its owner alone (`chmod -R o+rX` it), or one on
  an NTFS or exFAT drive mounted with `dmask=077` or `fmask=177`, as desktops
  often mount them, stops the launch with a message. Anything else bound in
  that the sandbox's user cannot read is left out with a warning.
- The first launch, and one after `sandbox-uid run` or a change sandbox-game
  makes itself (an executable copy, a registry put back), hands the capture
  over file by file, which shows on large Wine prefixes.
- Should the sandbox's uid go -- its range in `/etc/subuid` changed or
  removed -- its files are left with an owner nobody can act for but root.
  The launch says so, with the command that gives them back to the user:
  `sudo chown -R "$USER": ~/game-sandboxes/NAME`.

### The systemd backend

`SANDBOX_SEPARATE_UID=systemd` gets the game a uid of its own another way.
systemd-nsresourced lends each launch a transient range of 64K uids, and
systemd-mountfsd mounts the user's folders for it idmapped, showing their
files as the game's. So the capture stays the user's on disk: `ls -l` shows
them as the owner, with no ACL entries, and a save is edited as anywhere else.
The game's folder and Proton go through the kernel's overlay, not
`fuse-overlayfs`. Reading game files avoids the FUSE overhead, and edits made
straight in `overlay/rw/` usually show up in the running game immediately. For reliable
live updates, use `sandbox-attach --put` as described below. There is no
`/etc/subuid` range and no `newuidmap`.

The game still runs as a uid that is neither the user's nor another sandbox's, a
different one at every launch. Only what the sandbox binds in is shared with
it: the capture, the game's folder, Proton, the launcher's helpers, and from
the user's runtime folder only the Wayland and sound sockets, each bound from
a per-launch folder under `$XDG_RUNTIME_DIR/sandbox-game-sockets/` that holds nothing
else. Everything else of the user's stays as closed to it as its permissions
make it.

The setting sticks to a capture, as `1` does. Switching a capture between
`1`, `systemd` and `0` keeps its files: from `1` they are given back to the user
first, and the replaced folders `fuse-overlayfs` marked in `overlay/rw/` get the
kernel's mark as well. The old subordinate uid's ACL entries are removed
before that uid is released.

It needs systemd 261.4 or later, on
SELinux systems a policy module for the two services, and for the GPU copies
of the render nodes that an administrator's helper keeps for each allowed user. On openSUSE
Tumbleweed, `sudo ./install.sh --systemd-backend "$(id -u)"` installs that
setup. Its explicit administrator install/removal modes are separate from the
ordinary per-user install: see [`systemd-backend/`](systemd-backend/README.md).
From systemd 263, the folders a sandbox writes to, such as its capture, must
be on btrfs, ext4, xfs, f2fs, vfat or tmpfs; NTFS, exFAT, ZFS and network
file systems are refused at launch. Folders it only reads, such as the game's
own folder, can be on any file system.

`--net` works as with the other backends, with the same rules. The game's
network belongs to the sandbox's namespace rather than to bwrap's, and pasta
runs as the sandbox's transient uid too. `sandbox-attach`, including `--put`,
works as with the other backends. Use `--put` to change a live overlay;
editing `overlay/rw/` directly is not guaranteed to reach the running game.
`sandbox-uid run CAP -- CMD...` runs the command as the user, since the
capture already belongs to them. Both delegation workers must report the same stable
version, 261.4 or later; an unavailable or unsupported backend stops the
launch before changing the capture. With a single user id mapped on files,
what the game creates gets the user's uid as its group id too.
The user's primary group must have their uid's number, and the files the game
writes to, connects to or copies up must belong to it: the kernel lets no one
write to a file whose group the mapping lacks. Other layouts are refused
before changing a capture, naming the folders to regroup; see
[The account's group](systemd-backend/README.md#the-accounts-group).

Expect a launch to take a little longer than under the other backends, by up
to a few seconds for the first one in a while. systemd-nsresourced serves
requests from a pool of worker processes, and each worker loads its BPF write
restriction afresh the first time it registers a namespace or a mount, a
second or two of CPU apiece. A launch makes one such request for the namespace
and one for each folder it delegates, which spread over the workers, and a
worker is replaced after five minutes or 64 requests. Those requests include
user lookups: polkitd checks each of a launch's requests and looks up the
caller's groups to do it, and through nss-systemd that reached nsresourced too
— 13 lookups per request for a user in seven groups, so that every launch met
fresh, cold workers. The administrator setup keeps polkitd's lookups away from
nsresourced (see [systemd-backend/README.md](systemd-backend/README.md)). On a
desktop with systemd 261.4, a namespace and ten folders then took 0.04 s per
request once the workers were warm, where two or three of them had met a cold
worker at 2.4 s each in every launch before. When workers are cold,
`sandbox-uid` limits the cost: as soon as it meets a cold one — the allocation
or a folder taking long — it holds idle connections to nsresourced's socket,
one for each other waiting worker (counted by their process titles), so that
the remaining registrations go to the worker just warmed, and a launch meets
one cold worker at most. On a Ryzen 7 3800X VM, a launch delegating ten
folders took 6.8 s cold without that and 1.2 to 1.4 s with it. Holding
connections makes nsresourced start more workers, so it is done only when a
cold worker is met, and it depends on systemd's implementation details — the
pool, the workers' titles and the order they accept connections in; if they
change, it only stops helping. Launches take turns with nsresourced, since one
holding connections would leave another's allocation without a free worker,
and an allocation that times out is retried: eight launches started together
all succeeded, where five of them failed after 25 s before. To see where a
launch spends its time, start it (or the manager) with `SANDBOX_GAME_TRACE=1`:
every step of `sandbox-game` and the systemd backend's phases are written,
timed, to standard error — the manager's `lastrun.log`.

## Preferences file format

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
isolation=bwrap|vtest|microvm
vm_memory=
vm_cpus=
virtual_gpu=0|1   # legacy alias for isolation=bwrap|vtest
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
env=WAYLANDDRV_PRIMARY_MONITOR=HDMI-1 SOME_OTHER=value
proton=auto|<install name>
dotnet=0|1
with_proton=|auto|<install name>
lan=0|1
mac_vendor=0|1
lan_allow=10.0.50.105:443, 192.168.1.0/24
private_hosts=0|1
ro_folders=/mnt/Games/Library:/home/user/Downloads/Games
hosts=10.0.50.105 lobby.example.com login.example.com, 255.255.221.21 telemetry.example.com
hosts_writable=0|1
discord=off|detect|full
discord_app_id=|<17 to 20 digits>
require=landlock,scoped,private-display,limits,audio,seccomp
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
them. Other engines run such a setting as plain native Wayland. `wayland_x11`
is read from the same file as the rest of the display choice: a game's own
file that sets `wayland`, `gamescope` or `host_x11` without it does not get split display
from the defaults. `x11_exe` is optional and only applies to that mode. An
empty value uses the runner's own built-in selection; names and path
fragments may contain spaces.

`env` explicitly adds variables to the clean sandbox environment, including
when launching from the file manager.

`hdr` does nothing with `host_x11=1`. `isolation=vtest` (or legacy
`virtual_gpu=1`) and `isolation=microvm` do not start with `host_x11=1`;
`isolation=microvm` also refuses `wayland_x11=1` and `separate_uid=1|systemd`.
`vm_memory` (e.g. `16G`, `8192M`) and `vm_cpus` (`1..255`) apply only when
`isolation=microvm`; empty values use the defaults (half of host RAM, logical
CPUs minus 2). See [Virtualized GPU](#virtualized-gpu) and [MicroVM](#microvm).
`dotnet` applies only to a native program recognised as needing a .NET runtime.
`with_proton` applies only when the game runs natively; empty means none.
It mounts the runner at `/proton` and sets `WINEDLLPATH` so Wine can find the
runner's separate DLLs. Point the native launcher at `/proton/files/bin/wine`.
When switching an existing prefix from another Wine, run that binary with
`wineboot -u` and `WINEPREFIX` set to the launcher's prefix before starting the
Windows game. This refreshes the prefix's builtin DLLs, including dependencies
needed by Direct3D; the native launcher manages its own prefix.
`nwjs` applies only to RPG Maker MV/MZ and names a found build by the version
in its directory name; `auto` is the newest, and `NWJS_DIR` overrides it.
`save_slots` and `text_hook` apply only to RPG Maker MV/MZ games and default
to `0`; see [RPG Maker MV/MZ — NW.js](#rpg-maker-mvmz--nwjs).
`kawariki` applies only under mkxp-z; it defaults to `1` and does nothing when
Kawariki is not installed.
`lan` and `lan_allow` apply only with `net=1`.
`hosts` and `hosts_writable` apply only with `private_hosts=1`; commas separate
the entries in `hosts`.
`ro_folders` lists [folders the game can read](#folders-a-game-can-read),
separated by colons as in `PATH`; a folder whose path has a colon in it, or
whose name ends with a space, cannot be listed. A game without a list of its
own gets the defaults' list, and the preferences show which folders that is;
a list of its own replaces it. As with `env`, an empty `ro_folders=` written by
hand in a game's file gives it none.
`discord` is `off`, `detect` or `full`, and a missing key means `off`; see
[Discord activity](#discord-activity). `discord_app_id` is 17 to 20 digits or
empty, and only matters with `detect` or `full`: empty means the game is
matched against the list of detectable games instead.
`require` lists the [required protections](#required-protections), separated by
commas; `all` means every one, and an empty value none.
`separate_uid`, `seccomp_policy` and `seccomp` override `SANDBOX_SEPARATE_UID`,
`SANDBOX_SECCOMP_POLICY` and `SANDBOX_SECCOMP`, respectively: per-game settings
win over defaults, which win over the environment. Unset controls remove the
key from the selected scope, restoring inheritance. A hand-written empty value
uses the environment directly. Without a uid choice in either preferences or
the environment, an existing capture keeps its previous backend. With no
seccomp choices, the filter is an enforced denylist. Log only allows the
blocked calls through and cannot satisfy `require=seccomp`.

## Known rough edges

**RPG Maker MV/MZ on native Wayland runs without a D-Bus session bus.** The
sandbox never provides one: it would open the keyring, the portals and gvfs to
the game. NW.js 0.110 and 0.116 both run on Wayland without it, but one game
(unrecorded) was once seen to segfault at startup on Wayland for want of a bus,
while X11 was fine. If a game does that, set its display back to X11 in
gamescope.

**MangoHud is off for RPG Maker MV/MZ.** Its GL shim is `LD_PRELOAD`ed into
every child, and Chromium spawns a zygote and its own renderer processes — the
window never appears and the process hangs until killed. An FPS counter on a 2D
RPG Maker game is no loss.

**`--wayland` is not for every engine.** Ren'Py bundles its own SDL, and
older builds (8.0 among them) have no Wayland driver in it: forced onto
Wayland they die at the GL test with "wayland not available". The launcher
looks for the driver in the game's `lib/` and, when only the X11 one is
there, drops `--wayland` for gamescope's private Xwayland, with a note in the
launch log. Under `--proton` it sets `STEAM_COMPAT_CONFIG=wayland`, which
GE, DW and CachyOS builds honour. Builds without winewayland need the default
gamescope mode; host X is never silently exposed as a fallback.

Proton under ordinary gamescope mode uses gamescope's Xwayland, `--wayland` or not.
Wine's Wayland driver requires `wl_subcompositor` and `wp_viewporter`, which
gamescope's own Wayland server does not offer, and with Proton's Wayland
setting it is the only driver Wine tries: the game would run with no display
at all, no window and no error. Inside gamescope the difference hardly
matters — the picture goes through gamescope either way, and Xwayland is as
far from the desktop.

**gamescope and the overlay.** `gamescope --mangoapp` is the supported way to
get MangoHud in there, and is what gets used — except when gamescope's own
Wayland socket is exposed as well (which is what makes winewayland work under gamescope). mangoapp
is a GLFW client: given a `WAYLAND_DISPLAY` it takes the Wayland path, libdecor
cannot find the globals gamescope offers, it falls back to X11, fails there too,
and gamescope's reaper restarts it forever. In that combination the shim is
preloaded into the game instead, against gamescope's general advice. Either
route reads the same config.

## Development

Running the tests, the systemd backend's probes and notes on how the pieces
behave are in [docs/development.md](docs/development.md).

## License

[AGPL-3.0-or-later](LICENSE).

The optional `sandbox-xwayland-satellite` helper installed via [the private
satellite build](docs/satellite.md) is licensed separately under MPL-2.0
(`scripts/get-satellite.sh` places its license text alongside the binary as
`satellite-LICENSE`). The games this runs are neither part of nor covered by
either.
