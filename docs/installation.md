# Installation

The [README](../README.md#install) has the one-line install. This page covers the
other ways to install, what ends up where, and the dependencies.

## Installing from a checkout

`./install.sh` in a checkout installs that checkout instead of downloading
`main`. Running it again, either way, updates in place.

## Installing another version

`REF=<branch or tag>` installs something other than `main` (`curl ... |
REF=<tag> bash`). Root installs from a pipe download only an immutable source:
`REF` must name a full commit hash or a release tag such as `v1.2.3`, not a
branch. Administrator commands such as `--selinux` run from a checkout, which
needs no download.

## Uninstalling

`./install.sh --uninstall`, or `... | bash -s -- --uninstall` through the pipe,
removes the scripts again. It leaves `~/game-sandboxes` (saves and Wine
prefixes), the preferences and the shared tools folder alone. The per-user
install, `--restrict-audio` and `--uninstall` refuse to run as root; the
explicit administrator modes are the only ones for `sudo`.

## Optional system changes

`./install.sh --restrict-audio` (or `... | bash -s -- --restrict-audio`)
additionally makes games' sound playback only; see [Sound](isolation.md#sound).
It changes the user's sound setup, so it is not done unless asked, and once done
every later install keeps it current. `--uninstall` takes it out again.

`./install.sh --gvisor` also builds the patched gVisor that `--gvisor` needs,
which takes a few minutes and downloads its source; see
[gVisor](advanced-isolation.md#gvisor). It is not rebuilt by later installs,
which say when it should be. `--uninstall` removes it.

On SELinux systems, `sudo ./install.sh --selinux` also loads a policy module that
confines the `pasta` behind `--net`; see [Network](isolation.md#network).

## What goes where

| File | Installed to |
|---|---|
| `sandbox-manager`, `sandbox-game`, `sandbox-attach`, `sandbox-get-runtime` | `~/.local/bin/` |
| Isolation helpers: `sandbox-seccomp`, `sandbox-landlock`, `sandbox-uid` | `~/.local/lib/sandbox-game/` |
| Shared code and dialogs: `sandbox-game-lib`, `sandbox-manager-lib.py`, `sandbox-game-dialog`, `sandbox-game-icon` | `~/.local/lib/sandbox-game/` |
| Desktop helpers: `sandbox-display`, `sandbox-discord-bridge`, and `gamescope-app-id.so` when a C compiler is there to build it | `~/.local/lib/sandbox-game/` |
| Engine helpers: `nwjs-casefold.js`, `nwjs-save-slots.js`, `nwjs-text-hook.js`, `sandbox-evb-unpack`, `sandbox-godot-pack`, `sandbox-kirikiri-prep` | `~/.local/lib/sandbox-game/` |
| Release keys for runtime downloads: `renpy-release-key.asc`, `kirikiri-release-mldsa87.pub`, `kirikiri-release-ed448.pub` | `~/.local/lib/sandbox-game/` |
| `xwayland-no-glamor` and `xwayland-dri3-filter`, for the virtualized GPU | `~/.local/lib/sandbox-game/virtual-gpu/` |
| `sandbox-gvisor` and `pulse.py`, `xwayland-fresh-buffers.so` when a C compiler is there to build it, and `runtime/` after `./install.sh --gvisor` | `~/.local/lib/sandbox-game/virtual-gpu/gvisor/` |
| MicroVM helpers: `sandbox-vm-supervisor`, `sandbox-vm-initramfs`, `sandbox-vm-guest-agent`, `build-sommelier.sh`, and `sandbox-vm`, `sandbox-vm-init` and `sandbox-vm-gpu-probe` when they are built | `~/.local/lib/sandbox-game/microvm/` |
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
`sandbox-evb-unpack` unpacks NW.js games that come packed into their `.exe` or a
`package.nw`. `sandbox-godot-pack` reads a Godot Windows export's pack header
and directory. Each of them is looked for in the checkout first, so a checkout
runs as it is, then in that folder, then on `PATH`.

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

### Desktop app and Nautilus scripts

| Binary | Usual package | Why |
|---|---|---|
| `nautilus` | `nautilus` | the scripts are Nautilus scripts |
| GTK 4, libadwaita and Python PyGObject | see below | desktop manager, preferences, launcher picker, error windows and confirmations; the manager needs libadwaita ≥ 1.5 |
| `notify-send` | `libnotify` / `libnotify-bin` / `libnotify-tools` | launch and warning notifications; fallback for error messages |

The dialogs use GTK 4 and libadwaita through the system Python bindings. On
Debian/Ubuntu, install `python3-gi`, `gir1.2-gtk-4.0` and `gir1.2-adw-1`; on
Fedora, `python3-gobject`, `gtk4` and `libadwaita`; on openSUSE,
`python3-gobject`, `python3-gobject-Gdk`, `typelib-1_0-Gtk-4_0`, `libgtk-4-1`
and `typelib-1_0-Adw-1`. See [PyGObject's installation
guide](https://pygobject.gnome.org/getting_started.html) for other
distributions. Without them, preferences and launcher pickers cannot open, and
the stop script leaves the game running when it cannot ask for confirmation.

Only the file-manager scripts are Nautilus-specific, and only for how they learn
what was selected — `sandbox-game` itself has no GUI dependency at all. Another
file manager with a scripts or custom-actions feature can call them the same way
if it sets `NAUTILUS_SCRIPT_SELECTED_FILE_PATHS`; otherwise they fall back to
the working directory.

### Optional features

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
| `SANDBOX_SEPARATE_UID=1` | `newuidmap`, `newgidmap`, `nsenter`, `setfacl`, `fuse-overlayfs` | `uidmap` on Debian and Ubuntu; see [A uid of its own](advanced-isolation.md#a-uid-of-its-own) |
| `--net` | `pasta` and `ip` | `passt` and `iproute2`; `pasta` is often already there as podman's network backend |
| Ren'Py SDK downloads (`sandbox-get-runtime`) | `gpgv` | `gpgv` on Debian and Ubuntu, `gnupg2` on Fedora, `gpg2` on openSUSE; checks the release's signature, and without it nothing is downloaded |
| KiriKiri engine downloads (`sandbox-get-runtime`) | `openssl` | checks the release's signatures, and without it nothing is downloaded; 3.5 or later checks both of them |
| `--dotnet` | a .NET runtime | the distribution's package, or Microsoft's install script into `~/.dotnet` |
| playback-only sound (`install.sh --restrict-audio`) | PipeWire 1.6.6 or later with `pipewire-pulse`, WirePlumber 0.5 with permission managers, a systemd user session | checked with PipeWire 1.6.9 and WirePlumber 0.5.17; the tests use `pactl`, `pacat` and `parec` (`pulseaudio-utils`) |
| `--virtual-gpu` | `virgl_test_server`, Mesa's Venus driver, Landlock ABI 6 | openSUSE: `virglrenderer-test-server` and `libvulkan_virtio`; see [Virtualized GPU](advanced-isolation.md#virtualized-gpu) |
| `--gvisor` | the same, and at install time Go 1.27.4 or later, `gcc`, `patch` | x86-64 only; `./install.sh --gvisor` builds it; see [gVisor](advanced-isolation.md#gvisor) |
| `--microvm` | `/dev/kvm`, `libkrun`, `virgl_render_server`, Mesa's Venus driver, `fuse-overlayfs`, `sommelier` | the full list is under [MicroVM](advanced-isolation.md#microvm) |

`bwrap --overlay` is the preferred path and is compiled in on most
distributions — check with `bwrap --help | grep overlay` — and `fuse-overlayfs`
is only the fallback for builds that lack it. A missing `mangoapp` is a warning,
not an error: the game still starts, without the overlay.

The runtimes games run on, such as Proton, NW.js or mkxp-z, are described under
[Windows games](proton.md) and [Other engines](engines.md).
