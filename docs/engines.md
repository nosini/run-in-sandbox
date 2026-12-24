# Other engines

Runtimes for games that do not need Wine. None is packaged with the project: each
is found at launch, and only the ones actually used need to exist. Windows games
are covered under [Windows games](proton.md).

## RPG Maker MV/MZ and other NW.js games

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
copy is a captured write in `overlay/rw/`, and a name that is already set is
left alone.

### Games packed into one file

Some MV/MZ games come as a single `Game.exe`: NW.js for Windows with the game's
files packed inside by [Enigma Virtual
Box](https://enigmaprotector.com/en/aboutvb.html). The launcher recognises such
an `.exe` (its `.enigma1` section and a packed `package.json` or `index.html`)
and runs the game with the Linux NW.js instead of Proton, as long as the folder
has no Linux build or other NW.js app first. Before NW.js starts,
`sandbox-evb-unpack` takes the packed files out, inside the game's sandbox, into
`/game`: they become captured writes in `overlay/rw/`, and the install stays as
it came. That happens on the first start and again only when the `.exe` changes.
**Reset install** removes the unpacked files along with the rest of
`overlay/rw/`, so the next start unpacks them again. Save files are kept, as for
any game.

Only what Enigma Virtual Box puts in the `.exe`'s own folder is unpacked.
Files it maps to Windows folders such as `%Application Data%` are left out, and
so are the Windows NW.js runtime's files beside the `.exe` (`*.exe`, `*.dll`,
`*.pak`, `locales/`, `swiftshader/`), which the Linux NW.js replaces. Names
that would leave the game folder, and links in place of a folder, stop the
unpacking with an error in the log. The format follows
[evbunpack](https://github.com/mos9527/evbunpack) (Apache-2.0); files packed
with compression take longer to unpack than stored ones. **Launch with**
Proton in the preferences runs the `.exe` itself instead.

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

### File names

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

### Save slots and copying dialogue

Two optional RPG Maker MV/MZ plugins come with the launcher, both off unless
chosen per game or in the defaults:

- **Save slots** (`save_slots=1`) gives the save screen 500 slots instead of the
  game's own number, usually 20; a game that has more keeps them. On MV it also
  keeps the save list from re-reading the global save information for every slot
  it draws.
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

### Sound

NW.js is Chromium, and tells the sound server it is "Chromium" like every
Chromium browser, so an audio router (pulsemeeter, qpwgraph rules) would send
the game wherever the browsers go. The launcher renames its sound client to
the game's folder name (non-alphanumerics as `_`), the name its process runs
under too. For WirePlumber to remember the game's device apart from the
browsers', it also takes `--restrict-audio`: see [Sound](isolation.md#sound).

### WebGL

**WebGL** in the preferences (`webgl=vulkan`) starts NW.js with WebGL on ANGLE's
Vulkan backend (`--use-angle=vulkan
--enable-features=Vulkan,DefaultANGLEVulkan,VulkanFromANGLE`). Left to itself,
Chromium runs WebGL on OpenGL ES under Wayland, not the desktop OpenGL it uses
on X11. With Mesa on an RX 9070, that drew an RPG Maker lighting plugin's
darkness solid black beyond a circle around the player, most likely because the
driver computes the shader's `mediump` in 16 bits, which only OpenGL ES honours.
Under Vulkan, as under X11, it draws correctly on the GPU. Whether it helps
depends on the GPU and driver, so it is off unless chosen; it applies whichever
display the game uses.

## RPG Maker XP/VX/VX Ace

[mkxp-z](https://github.com/mkxp-z/mkxp-z) reimplements the RGSS runtimes, so
these games run as native Linux programs with no Wine anywhere.

### Installing mkxp-z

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
`~/.local/lib/mkxp*`, `~/mkxp*` and `/opt/mkxp*`; `MKXP_DIR=/path` overrides.
Not under `~/Games`: downloaded games usually go there, and a game folder made
to look like a runtime would then run other games.

### Kawariki

[Kawariki](https://github.com/Orochimarufan/Kawariki) (GPL-3.0) is a preload
that patches Windows-only RGSS scripts and plugins. It is not bundled: it is
searched for under `~/.local/share/kawariki*`, `~/.local/lib/kawariki*`,
`~/kawariki*` and `/opt/kawariki*`, and `KAWARIKI_DIR=/path` overrides. Its
preload entry point is added last in the captured `mkxp.json`, after
`win32_wrap`, as Kawariki's own launcher does. When a game's scripts call
`Win32API.new`, Kawariki replaces the stock Win32API, `win32_wrap`'s included,
with its own: the common kernel32 and user32 calls (ini files, key state, cursor
and window queries) are implemented, and any other call becomes a stub that does
nothing and says so in the log. A game that worked better with `win32_wrap`
alone can turn Kawariki off with `kawariki=0`. The root is mounted read-only at
`/kawariki`; a game without Kawariki installed runs without it.

### mkxp.json

`mkxp.json` is generated from the runtime's own commented one on first launch,
however that is laid out, with `gameFolder` and the preload scripts added,
and then left alone, so per-game tweaks — a soundfont, RTP paths, `fontSub` —
survive the next start. The one exception is Kawariki's own `preloadScript`
entry, which is added or removed on each launch from the `kawariki` setting;
everything else in the file stays byte for byte as written. A file without a
`preloadScript` array is left alone, with a warning.

Japanese games want a Japanese font installed — VL Gothic is the usual one — for
`fontSub` in `mkxp.json` to have anything to substitute.

## Pixel Game Maker MV / Action Game Maker MV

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

## Ren'Py games released for Windows only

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
Checking the signature and unpacking the archive each happen [in a sandbox of
their own](isolation.md#runtime-downloads), which needs bubblewrap.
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
are in the runtime and must match the game's `renpy/`. Another build of the same
release (8.3.7 for a game made with 8.3.7.24061811) will do, with a note in the
log. Several SDKs can be unpacked side by side. They are also searched under
`~/.local/opt/renpy*`, `~/renpy*` and `/opt/renpy*`;
`RENPY_SDK_DIR=/path/to/sdk` overrides. Not under `~/Games`: downloaded games
usually go there, and a game folder made to look like a runtime would then run
other games.

Right-click the game folder or its `.exe` and choose **Sandbox game**. A
Ren'Py game is recognised by `renpy/` and `game/` beside `NAME.py` and
`NAME.exe`, with no `.sh` and no Linux runtime of its own. With its SDK
unpacked it runs natively, and the library lists it as **Ren'Py · Linux
runtime from its SDK**. Without the SDK it runs under Proton, listed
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

## Godot games exported for Windows only

A Godot game exported for Windows is `NAME.exe` beside `NAME.pck`, or with the
pack embedded at the end of `NAME.exe`. The official Linux release runtime
loads `NAME.pck` from the folder of its own executable, so the game runs
natively with the runtime of the same engine version.

In Sandbox Manager, the game's page and **Engines…** in the menu download it
with one click. From the shell, `sandbox-get-runtime` does the same. It reads
only the Linux release runtime and `version.txt` out of the version's export
templates on
[godot-builds](https://github.com/godotengine/godot-builds/releases), about 25
MB of the 1 GB archive, and checks each file's CRC-32 from the archive. That
catches a damaged download; that the runtime is Godot's own rests on HTTPS to
GitHub. The archive is read [in a sandbox of its
own](isolation.md#runtime-downloads). The files go into
`~/.local/share/godot-VERSION-stable-runtime/`, apart from the Godot editor's
own templates folder:

```sh
sandbox-get-runtime ~/Games/SomeGodotGame     # reads the version from the game
sandbox-get-runtime godot 4.3                 # or names it: 4.4.1, 3.6, 4.5-rc2
```

The export templates of that version, installed by the Godot editor from
**Editor > Manage Export Templates**, work as well. By hand, for Godot 4.x,
download `Godot_v4.3-stable_export_templates.tpz` (or the game's version) from
[godot-builds](https://github.com/godotengine/godot-builds/releases), then
unpack its Linux runtime into the templates folder:

```sh
mkdir -p ~/.local/share/godot/export_templates/4.3.stable
unzip -j Godot_v4.3-stable_export_templates.tpz \
  templates/linux_release.x86_64 templates/version.txt \
  -d ~/.local/share/godot/export_templates/4.3.stable
```

Godot 3.x uses `~/.local/share/godot/templates/3.6.stable/` and
`templates/linux_x11_64_release`. On aarch64 the files are `linux_release.arm64`
and `linux_x11_arm64_release`. Runtimes are found under
`$XDG_DATA_HOME/godot/export_templates` (4.x) and
`$XDG_DATA_HOME/godot/templates` (3.x), then under `godot*` in `~/.local/share`,
`~/.local/opt`, `~` and `/opt` (not `~/Games`, where a downloaded game could
pass for one), as a template folder itself or its `templates/` subfolder, and as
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
`~/.local/share/godot` for the native game. When `~/.local/share/godot` already
holds saves of a native run, those are what the game sees, and the launch notes
that the Proton run's were left out. A project with a user folder of its own
(`application/config/use_custom_user_dir`) keeps its saves in
`AppData\Roaming\<folder>` on Windows and `~/.local/share/<folder>` on Linux;
the folder's name comes from the game's pack, as the engine of its version works
it out on each system, and that folder is bound the same way.

## KiriKiri

KiriKiri (KAG3) visual novels are recognised by `data.xp3`, any other `.xp3`
archive at the top of the game folder, or a loose `startup.tjs` at the top or
in `data/`. A release that keeps all of this in one subfolder, such as `game/`
with Locale Emulator beside it, is recognised from the folder above as well, as
long as the only `.exe` files next to the subfolder are Locale Emulator's.
Locale Emulator does not work under Proton, so selecting `LELauncher.exe` starts
the game it came with instead.

One engine runs all of them natively: krkrsdl3, an SDL3 port of KiriKiriZ, built
from source with a menu bar for the game's own menus by the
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
`SHA256SUMS` with `openssl` against the bundled ML-DSA-87 and Ed448 release keys
(`kirikiri-release-mldsa87.pub` and `kirikiri-release-ed448.pub`), and checks
the downloaded binary against that signed digest. On systems with OpenSSL older
than 3.5 (without ML-DSA-87), it falls back to verifying the Ed448 signature
alone and prints a note. `openssl` runs [in a sandbox of its
own](isolation.md#runtime-downloads), so installing a release needs bubblewrap;
installing a file or URL does not. Each release also carries a GitHub build provenance
attestation, which `gh attestation verify krkrsdl3-linux-x86_64 --repo
nosini/kirikiri-native` checks when signed in to GitHub. The engine goes to
`~/.local/share/kirikiri/krkrsdl3`; `KRKRSDL3=/path/to/krkrsdl3` or
`--kiri=RUNTIME` picks another one, and one on `PATH` is used when neither is
set and nothing is installed there.

With krkrsdl3 installed, the game starts natively and the library lists it
as **KiriKiri · krkrsdl3**. Archives the engine cannot read, such as encrypted
ones, keep the game on Proton, as does a missing engine. Saves are shared
between the two, so a game can move to krkrsdl3 and back. From the shell:

```sh
sandbox-game --kiri ~/Games/SomeKiriKiriGame
```

## Native programs that need .NET, or run Wine themselves

Some games come with a Linux launcher of their own, written in .NET, that
downloads the Windows game and starts it with Wine. A private server's launcher
is a typical example. Two preferences cover what such a launcher needs from
outside the sandbox. Both apply only when the game runs natively, through a
`.sh` or the launcher itself.

**.NET runtime.** A .NET program published without the runtime bundled stops at
once with *You must install .NET to run this application*, even when .NET is
installed: the sandbox does not show the home folder or the usual install
locations. When the game folder holds such a program (a
`NAME.runtimeconfig.json` naming a framework, beside a Linux `NAME`), the
preferences offer **.NET runtime**. It is off until turned on. Then `--dotnet`
finds the host's install and mounts it read-only at `/dotnet`. It looks in
`$DOTNET_ROOT_X64` or `$DOTNET_ROOT_ARM64` before `$DOTNET_ROOT`, then
`/etc/dotnet/install_location`, `~/.dotnet`, `/usr/share/dotnet`,
`/usr/lib64/dotnet`, `/usr/lib/dotnet`, `/opt/dotnet` and beside the `dotnet` on
`PATH`. `--dotnet=DIR` names it outright. If a launch fails with that message,
the failure window says which of these to change.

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
