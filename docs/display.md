# Display

By default a game runs in gamescope, on an X server of its own. The
[preferences](configuration.md#the-preferences-window) offer the other displays
a game can use; from the shell they are options:

| Display | Option |
|---|---|
| X11 in gamescope | the default, or `--gamescope=ARGS` to pass arguments |
| Native Wayland in gamescope | `--wayland --gamescope` |
| Native Wayland | `--wayland` |
| Native Wayland with private X11, for Proton launchers | [`--wayland-x11`](proton.md#native-wayland-with-x11-launcher-windows) |
| The host's X server, for trusted games only | `--host-x11` |
| None | `--headless` |

What a game can reach of the desktop in each is described under
[Display access](isolation.md#display-access).

## HDR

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

## Taskbar icons

The manager maintains a hidden taskbar entry for every game without an
applications-menu shortcut, in that shortcut's place:
`~/.local/share/applications/sandbox-game-NAME.desktop` with `NoDisplay=true`
and `X-RunInSandbox-Hidden=true`. They are created as the library loads and
before Play starts the game, follow name and icon changes, and are removed when
the sandbox is deleted in the manager. They do not appear in the applications
menu or on the desktop. Enabling an applications-menu shortcut replaces the
hidden entry; disabling it restores one.

On KDE Plasma, whose compositor names every window of a sandbox after its
Wayland security context (see [Display access](isolation.md#display-access)), the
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
  builds (see [Window names](proton.md#window-names)).
- In Proton split display mode (`--wayland-x11 --x11-backend=satellite`),
  the [private satellite helper](#private-satellite-build) gives X11 windows the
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

### Changing how windows are matched

To disable the relay for a game, add `SANDBOX_DISPLAY_RELAY=0` to its
environment in **Settings**. Set it to `1` to force the relay even on a desktop
with Wayland security contexts or for an SDL runner. The CLI accepts `--wayland
--env SANDBOX_DISPLAY_RELAY=1` or `--host-x11 --env SANDBOX_DISPLAY_RELAY=0`.
Explicit display or SDL ID overrides take precedence. The relay never runs for
non-microVM Proton, gamescope, headless launches, or TCP X11 `DISPLAY`
addresses.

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

## Known problems

### RPG Maker MV/MZ without a session bus

The sandbox never provides a D-Bus session bus: it would open the keyring, the
portals and gvfs to the game. NW.js 0.110 and 0.116 both run on Wayland without
it, but one game was once seen to segfault at startup on Wayland for want of a
bus, while X11 was fine. If a game does that, set its display back to X11 in
gamescope.

### MangoHud with RPG Maker MV/MZ

MangoHud is off for these games. Its GL shim is `LD_PRELOAD`ed into
every child, and Chromium spawns a zygote and its own renderer processes — the
window never appears and the process hangs until killed. An FPS counter on a 2D
RPG Maker game is no loss.

### Games without Wayland support

`--wayland` is not for every engine. Ren'Py bundles its own SDL, and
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

### MangoHud under gamescope

`gamescope --mangoapp` is the supported way to get MangoHud in there, and is
what gets used — except when gamescope's own Wayland socket is exposed as well,
as it is for native Wayland games (`--wayland --gamescope`). mangoapp is a GLFW
client: given a `WAYLAND_DISPLAY` it takes the Wayland path, libdecor cannot
find the globals gamescope offers, it falls back to X11, fails there too, and
gamescope's reaper restarts it forever. In that combination the shim is
preloaded into the game instead, against gamescope's general advice. Either
route reads the same config.

## Private satellite build

The private satellite build comes from
[nosini/xwayland-satellite](https://github.com/nosini/xwayland-satellite).
Its popup lifetime fixes, the `-app-id` option that names every window of a
game after its sandbox, and their regression tests are maintained in that
fork.

Get and install the fork's prebuilt helper:

```sh
./scripts/get-satellite.sh
```

`scripts/get-satellite.sh` pins a reviewed fork commit, the `sandbox-*` release
built from it, and that release's SHA-256. It downloads the release's
x86_64 tarball, refuses it unless the checksum matches and the tarball names
the pinned commit, and installs `sandbox-xwayland-satellite` and
`satellite-LICENSE` directly into `~/.local/lib/sandbox-game/`. The fork's
`Release` workflow builds the tarball on Ubuntu 24.04; it needs libxcb and
xcb-util-cursor at runtime, and Xwayland.

`./scripts/get-satellite.sh --from-source` builds the same pinned commit here
instead, as does any machine other than x86_64. That needs Git, Cargo and
Rust, Clang, pkg-config, and the development packages for XCB and
xcb-util-cursor. Build on the machine where it will run, or with compatible
libraries. Temporary build files go in
`${XDG_CACHE_HOME:-~/.cache}/sandbox-game/satellite-build` (removed on exit);
`SATELLITE_BUILD_DIR` selects another directory, and `SANDBOX_HELPERS_DIR`
overrides the installation folder.

Both the installed launcher and direct checkout runs find the binary under
`~/.local/lib/sandbox-game/` automatically, and rerunning `./install.sh` keeps
it in place. To return to the system satellite, remove
`~/.local/lib/sandbox-game/sandbox-xwayland-satellite` and
`~/.local/lib/sandbox-game/satellite-LICENSE`. Uninstalling sandbox-game
removes both files.

The launcher mounts the helper read-only inside the sandbox and protects its
internal Wayland socket with the same Landlock rules as the system backend.
