# Windows games

Windows programs run under Proton. Which install is used, and the options below,
can be set per game in the [preferences](configuration.md).

## Proton installs

Any Proton install, meaning any directory holding an executable `proton` script
— that test also rejects the plain Wine builds people drop into
`compatibilitytools.d`. Searched under Steam's `compatibilitytools.d` and
`steamapps/common`, native and Flatpak, plus
`/usr/share/steam/compatibilitytools.d`, and native and Flatpak Bottles runner
folders; newest wins, ranked by the timestamp in each `version` file.
`--proton=VER` matches by name substring or takes a path, and `PROTON_DIR=/path`
overrides the search entirely. `sandbox-game --list-proton` prints what it
found.

Steam does not have to be running, or even installed, as long as a Proton
directory exists somewhere on the list — unpacking a Proton-GE release into
`~/.steam/root/compatibilitytools.d/` is enough. The prefix is always built
fresh under the capture directory, so existing Steam prefixes are never touched.
The Proton install is never changed either: it is mounted with an overlay whose
writes are thrown away when the game exits. Valve's Proton builds need that,
since they lock a file in their own folder on every start.

## Registry backups

Wine saves the prefix's registry every 30 seconds while a game runs, but never
makes sure it reached the disk. A crash or power cut soon after can leave
`system.reg` and `user.reg` empty (XFS does), and Wine then calls the prefix a
32-bit installation and starts nothing. Before and after each launch, the
sandbox keeps a copy of each registry file that is still whole in
`registry-backup/`, and puts it back over one that is not; the launch log says
so, and the damaged file stays beside it as `system.reg.damaged` and the like.

## Games that expect Steam

Proton normally starts a game through its own `steam.exe`, which makes Windows
programs believe a Steam client is running. There is never one in the sandbox,
so a launcher that can also sign in through Steam would offer only a Steam
login that cannot work. Proton builds that support umu's non-Steam mode, such
as GE-Proton and builds based on it, therefore start programs with plain Wine,
as umu does for games that are not from Steam. A game that only runs when
started the way Steam starts it can have **Start through Proton's Steam
stand-in** turned on in its preferences (`steam=1`, or `--steam` from the
shell). Valve's own Proton builds always use `steam.exe`.

## Tray icons and menu bars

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

## Window names

Proton's Wine gives every game's windows the same app ID, `steam_proton`, so
the desktop cannot tell which game a window belongs to. The sandbox sets
`WINE_WMCLASS` to the sandbox name, which builds that read it, such as
DWProton, turn into `steam_app_NAME`; others ignore it. An explicit `env=`
entry still wins.

## NTSYNC

Proton games also get `/dev/ntsync` where the kernel has it (6.14 and newer):
Windows' thread synchronisation done in the kernel instead of by wineserver or
fsync, which Wine and Proton builds that know it use on their own, to the
benefit of CPU-bound games. It is a young driver, one more within a game's
reach, so no other engine gets it. `sandbox-game --check` says whether it is
there and can be opened.

## 32-bit programs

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

## Video playback

Videos go through GStreamer. Proton brings its own plugins, built for Steam's
runtime, and outside it some cannot load: its FFmpeg plugin, which decodes most
video, needs a `libvpx.so.9` that current distributions no longer ship. A game
then fails to play its videos, and may blame the network. So both Proton games
and native launchers using **With Proton** get the system's GStreamer plugins
too, searched before Proton's, as Flatpak apps use their runtime's. Install the
distribution's GStreamer plugin packages (good, bad, ugly and libav) for the
formats games use. For H.264, the most common one, FFmpeg with H.264 may be
needed from an extra repository (Packman on openSUSE, RPM Fusion on Fedora) or
the OpenH264 plugin with Cisco's library.

Games that stream their videos over HTTPS hit one more snag on distributions
whose GnuTLS takes its default settings from the system crypto policy, such as
openSUSE and Fedora. Wine switches that policy off for its own TLS, which also
leaves the default empty for GStreamer's downloads, and every connection fails.
The sandbox has GLib, which GStreamer downloads through, ask for GnuTLS's own
`NORMAL` settings by name (`G_TLS_GNUTLS_PRIORITY`) instead, which is no
stricter than Wine intended. Wine's own TLS is left as Wine sets it up: given
any other policy file, Wine would drop the TLS versions programs ask for, and
installers such as Microsoft's WebView2 setup then fail to connect.

## Choosing the monitor

In native Wayland, Wine takes the monitor at the desktop's top left corner for
the main one, and some games always go fullscreen there. **Main monitor for
Wayland windows** in the preferences picks another. It sets
`WAYLANDDRV_PRIMARY_MONITOR` to the monitor's connector name, such as `DP-1`,
which only some runners read, GE-Proton among them. The name belongs to the port:
after plugging the monitor in elsewhere, choose it again.

It does not move X11 windows. In split display that means the game follows the
choice, while the desktop places a launcher on X11: GNOME, for example, may open
one on the main monitor from its own display settings.

On the command line:

```bash
sandbox-game --proton --wayland --env WAYLANDDRV_PRIMARY_MONITOR=DP-1 ~/Games/SomeGame /game/game.exe
```

## Native Wayland with X11 launcher windows

Some Proton builds can select the graphics driver per process: the game uses
native Wayland while a launcher or browser helper uses X11. Choose **Native
Wayland + private X11 (split)** in Display settings for this arrangement.
The game talks to the desktop's Wayland compositor, as with native Wayland;
X11 windows run through gamescope's private Xwayland by default. The host's
X server and authentication cookie are kept out of the sandbox.

This requires a runner implementing `WINE_GRAPHICS_DRIVER` and per-process X11
selection, such as [DWProton
11.0-14](https://github.com/dawn-winery/dwproton-mirror/releases/tag/dwproton-11.0-14).
The runner supplies its own launcher selection. **X11 executable (optional)**
adds an executable basename or Windows path fragment through
`PROTON_USE_X11_EXCLUSIVE`; leave it blank to use only the runner's selection.

```sh
sandbox-game --proton=DWProton --wayland-x11 --x11-exe=Launcher.exe ~/Games/Example /game/Launcher.exe
```

For separate launcher windows on the desktop, choose **Satellite** in **Private
X11 backend**, or add `--x11-backend=satellite` to that command. This optional
backend requires `xwayland-satellite` and `Xwayland` on the host. They are taken
from the user's `PATH`, `~/.cargo/bin` included, and mounted into the sandbox
read-only. It starts a private X server for this sandbox and keeps it running
until the game exits. Closing a launcher window leaves that server and the game
running; if the server fails, the launch ends. The game starts once Xwayland
answers, within 30 seconds; set `SANDBOX_X11_TIMEOUT` to a number of seconds on
a slower machine. Gamescope remains the default.

Satellite uses the desktop's window management and scaling. Gamescope's
resolution and fullscreen settings do not apply; saved arguments are kept for
switching back. Explicit `--gamescope` or `--gamescope=ARGS` is rejected with
satellite. Satellite's window positioning and Wine scaling can differ from
gamescope; test launcher popups and mixed Wayland/X11 coordinates with the
runner in use. If launcher popups crash satellite with `destroyed popup not top
most popup`, use the project's [private satellite
build](display.md#private-satellite-build).

With the default gamescope backend, its window opens beside the game's when the
first X11 program starts. Closing it ends the X11 programs in it, such as a
launcher, but not the game, and the next X11 program opens it again. A launcher
closed this way counts as a normal exit, not a failure with exit code 1. It
stays a window: fullscreen, it would cover the game, so the fullscreen setting
is ignored in this mode. Gamescope's resolution applies to the X11 windows; the
native Wayland game uses its own window and display settings.

Wine places the X11 windows on the same desktop as the game: the monitors
side by side at their full pixel size, so two 4K monitors at 150% scaling make
a 7680×2160 desktop. Gamescope's X screen is made that size at launch, read
from the compositor's monitor layout, so every window lies on it and clicks
land where the pointer is drawn. The size of gamescope's own window does not
change. Monitors added or rearranged while the game runs only take effect at
the next launch. A nested size set by hand (`-w`/`-h` in gamescope's
arguments) is kept as is.

MangoHud wraps the whole Proton command in this mode, so X11 launcher windows
can show the overlay too. Its shortcut polling normally keeps an X11 connection
open even inside a native Wayland game, which terminates the game when gamescope
closes. With the gamescope backend the sandbox clears MangoHud's shortcut
bindings, keeping the overlay and configured FPS limit working without that
connection. Its hotkeys for toggling the overlay, changing limits and starting
recordings are therefore unavailable with that backend. Satellite keeps the
shortcuts enabled. Other MangoHud settings still apply, including per-executable
config files and explicit `MANGOHUD_CONFIG` values. If the config hides the
overlay with `no_display`, set `no_display=0` to show it.

## Mod loaders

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
  sandbox's `overlay/rw/` (see [What lands where](usage.md#sandbox-folders)).
  Once a file such as a BepInEx config has been written there, that copy hides
  the one in the game's own folder, so edit it under `overlay/rw/`, or put new
  plugins there. `--reset-install` throws these changes away, configs included.
- BepInEx 6 for IL2CPP games downloads Unity's base libraries on its first
  start, and then takes a while generating its own files. Give that one
  start internet access, or download the zip by hand and put it in
  `BepInEx/unity-libs/`. BepInEx 5, for Mono games, downloads nothing.
- If nothing loads, look for `BepInEx/LogOutput.log` under `overlay/rw/`. If it is
  missing, the mod loader's DLL never ran.
