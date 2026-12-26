# Everyday use

Managing games in Sandbox Manager, the folders their saves are in, running other
programs beside a game, and showing it in Discord.

## Sandbox Manager

The manager lists the sandboxes in a searchable sidebar. Select a game to
launch or stop it, view its log and playtime, open its files, or change its
settings. Closing the manager leaves running games open.

### The library

The filter below search switches between **All games**, **Installed in sandbox**,
and **External game folder**. The location of the game's files determines the
category, independently of which runtime it uses. Older entries with an unknown
location remain visible under **All games** until their folder is located.

Under each title the list shows what Play starts the game with, as **Overview →
Runs with** does: RPG Maker MV/MZ on NW.js, RPG Maker XP/VX/VX Ace on mkxp-z,
Pixel Game Maker MV on its Linux player, Ren'Py's own Linux build, a Godot game
on its official Linux runtime, a KiriKiri game on krkrsdl3, another Linux
program, or a Windows program under Proton, which **Launch with Proton** in the
settings also chooses. The search matches this text as well as the title, so
`mkxp` or `VX Ace` lists the games mkxp-z runs, `renpy` the Ren'Py games, and
`godot` the Godot games. It names the engine family, the same one the launcher
goes by: the launcher does not tell XP, VX and VX Ace apart, nor MV and MZ. A
game added by an older version has its engine detected once its folder is found,
and keeps it.

The manager caches engine detection in each sandbox's `detect.json`. Changes
to the selected file, the top level of the game folder, or installed runtimes
can trigger a new check. When four or more games need checking, the manager
splits the work among four workers. After changes deeper in a game folder,
**Refresh library** clears the detection cache and the folder index. To see
how long each step takes, close the manager and start it from a terminal with
`SANDBOX_MANAGER_TIMING=1 sandbox-manager`.

Game icons are picked up from the selected executable's embedded icon or nearby
PNG/ICO files. Extraction and image decoding run in a separate bwrap sandbox with
no network, home folder or display, under a syscall filter, and the manager
caches a small PNG. No icon searches or downloads are made.
If no suitable icon is found, the library uses its default game icon.

### Game details and shortcuts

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
`sandbox-manager --launch NAME`, which also works from a shell.

Visible shortcuts can be edited by hand. The manager updates the name,
`Exec`, `TryExec`, and the icon unless another icon was chosen. It updates
the window class set through Game details and preserves a class edited
by hand.

How windows are matched to a game's icon in the taskbar, and what to do when that
fails, is described under [Taskbar icons](display.md#taskbar-icons).

### Adding games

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

### Runtimes

Open **Engines…** in the manager menu for the Godot runtimes and Ren'Py SDKs
that Windows-only Godot and Ren'Py games run on natively (see [Other
engines](engines.md#renpy-games-released-for-windows-only)). It also has
krkrsdl3, the one engine for all KiriKiri games, with a button that downloads
its latest release or updates it; see [KiriKiri](engines.md#kirikiri). The window
lists the versions installed, with their folders, and the versions the library's games
still need, each with a **Download** button. Any other version can be typed in
and downloaded. **Remove** deletes a runtime the manager installed, or one
unpacked the same way by hand; the Godot editor's own export templates are
listed but left to the editor. The page of a game running under Proton for want
of its runtime has the same **Download** button under **Files**, or says why the
game cannot run natively. A download shows its progress in both places, and the
games' labels change as soon as it is installed. The window also lists the
Proton and NW.js installs found.

### Game folders that moved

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

### Installing a Windows game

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
and changes to the game folder stay in the sandbox. Additional installers run
through **Programs → Run installer** while the sandbox is stopped. Wine
configuration and the registry editor are available there too.

### Settings and logs

**Settings** uses the same preferences as the Nautilus scripts, including
runner, display, network access, mod loaders and environment variables. The
environment variables shown are those saved for the selected **Save for**
choice; a game's own list replaces the defaults' list. Save changes before
launching; changes apply on the next launch. **Logs** shows the latest launch
output, with an option to open the full log file.

The manager menu's **Default settings…** (**Ctrl+,**) opens a separate window
for viewing and editing the defaults, including the uid backend and seccomp
filter. It works with an empty library and shows settings for every runtime.
**Save defaults** applies the changes; closing the window leaves unsaved changes
alone. Each game's own settings still take precedence.

### Deleting

**Delete sandbox** removes its captured files, saves and Windows prefix after
confirmation. An existing game folder outside the sandbox is kept. A Windows
game installed into the sandbox is deleted with it.

**Remove Windows prefix**, in **Overview**, **Maintenance**, appears when a game
used to run under Proton and now runs natively. It removes the prefix the game
left behind, moving Godot and Ren'Py saves made under Proton to where the game
now looks. Any other files games left in the prefix's user folders are kept in
the sandbox folder, in `prefix-userdata`, laid out as on drive C:, and so is the
prefix's registry when games keep settings there; a dialog lists them, and
**Files** offers to open that folder. Running the game under Proton again makes
a new prefix.

## Starting games from the file manager

**Sandbox game** — right-click the game folder, or the thing inside it that
looks like a launcher: `www`/`index.html`/`package.json` for RPG Maker MV/MZ
(`package.nw` for another NW.js game), the `.sh`, the `.exe`. A Ren'Py or Unity
game shipping both a `.sh` and a `.exe` runs the Linux build rather than
emulating the Windows one, and an RPG Maker VX Ace game runs under mkxp-z rather
than dragging its `Game.exe` through Wine. A Ren'Py game released for Windows
only runs natively once its SDK is unpacked; see [Ren'Py games released for
Windows only](engines.md#renpy-games-released-for-windows-only). A Godot game
exported for Windows also runs natively once the official runtime of its exact
version is installed; see [Godot games exported for Windows
only](engines.md#godot-games-exported-for-windows-only). A KiriKiri game runs
natively once [krkrsdl3](engines.md#kirikiri) is installed. Pixel Game Maker MV
games use the Linux player when their project data is present, including when
selecting `player.exe`. `.exe` files are looked for at the top level first, then
deeper — past a top level with nothing but junk (installers, uninstallers, crash
handlers, redistributables) in it — and several candidates get a picker, with
the junk filtered out.

Output goes to `~/game-sandboxes/<name>/lastrun.log`, [up to a
limit](isolation.md#game-output), and a failure opens the last 80 lines in a
window. Warnings from the launcher itself (no
playback-only sound, limits it cannot set, a display mode it had to change)
come up as a notification a few seconds into a launch that is going well.

**Stop sandboxed game** — right-click the game, as for launching it, to end
its sandbox after a confirmation: `sandbox-game --stop` for a game hung in
fullscreen or one that will not quit, without a terminal.

## Sandbox folders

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

### Listing sandboxes

```sh
sandbox-game --list
NAME                                SIZE    PLAYED  LAST PLAYED      STATE
some-game                           1.2G    3h 12m  2026-09-24 18:10 running
```

`SIZE` is what `du` says, which counts blocks shared between games — Proton
files reflinked on XFS or btrfs — once for each of them.

### Resetting the install

`--reset-install NAME` is for after updating a game. Everything the game wrote
into its own install folder lives in `overlay/rw/`, and shadows the install
beneath it: left there, an old copy of a file would hide the updated one. This
throws `overlay/rw/` away, and lists what goes first, but keeps anything in it
with "save" in its name, in any case — plenty of engines keep saves inside the
install: RPG Maker MV and MZ in `www/save`, Ren'Py in `game/saves`, RPG Maker
XP/VX/VX Ace as `Save01.rxdata` and the like in the game folder itself. That
keeps a little too much at worst: an updated file that happens to be named so
stays hidden, rather than a save being lost. `home/` and the Wine prefix are
left alone.

### Removing a Windows prefix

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

### Deleting a sandbox

`--delete NAME` removes the whole capture folder; the game's preferences stay.
It refuses while the game runs and asks first when run in a terminal, as
`--reset-install` and `--remove-prefix` do.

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

### Other programs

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
translated to where they appear inside (`$HOME` and `/tools`), so the host path
can be pasted as it is. The capture home is live: anything copied into it shows
up in the running game at once.

#### Changing files in the game's folder

A change to the game's folder may not show up at once. What the game changed in
it is kept in `overlay/rw/`, and the game sees that through an overlay. The
kernel's overlay usually shows a change made straight in `overlay/rw/` at once,
but does not promise to; `fuse-overlayfs`, used by the [subordinate uid
backend](advanced-isolation.md#a-uid-of-its-own), keeps what it has read, so a
save copied into `overlay/rw/` while the game runs is not seen until it
restarts. `--put` goes through the overlay instead, as the game does, replacing
the file whole; a host path into `overlay/rw/` names the same file under
`/game`:

```sh
sandbox-attach --put ~/edited.rpgsave ~/game-sandboxes/NAME/overlay/rw/www/save/file1.rpgsave
```

### What an attached program can do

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

#### Input and output

It starts with the game's environment as the sandbox gave it, plus `TERM`; a
Windows program also takes Proton's run-time settings from `wineserver`. In
split display that includes the desktop's Wayland socket, which the program may
use as the game does. The `--shell` reads no `.bashrc` or profile. In a
terminal, the program gets a terminal of the sandbox's own, which
`sandbox-attach` relays, so the user's own terminal is never handed to it.
Elsewhere it gets `sandbox-attach`'s stdin, stdout and stderr, except that a
terminal never goes in: one handed in could still be read from once
`sandbox-attach` had ended, taking what is typed at the shell. Output to a
terminal goes through a pipe that `sandbox-attach` relays, so the program sees
no terminal there: many programs then hold back their output until they exit and
leave out colours. Input from a terminal is not passed on at all; the program
reads nothing there, and what is typed stays for the shell. To type input into a
program whose output goes elsewhere, pipe it in: `cat | sandbox-attach --exec --
PROGRAM > out.txt`. Anything the program leaves running in the background loses
its output once `sandbox-attach` has ended, a second at most after the program:
its writes fail from then on, and a native program is ended by them, as by
closing a terminal. `sandbox-attach` exits with the program's exit status. A
game started by an older version may not accept attached programs until it is
restarted.

### Known limits

CE's kernel-mode features — DBVM, the driver — do not work under Wine;
scanning, pointer maps and speedhack do.

On a distribution with the Yama LSM set to `ptrace_scope=1`, a sibling process
may not ptrace the game, which is how Wine reads its memory. Check with
`sysctl kernel.yama.ptrace_scope`; absent or `0` is what this needs.

## Discord activity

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
links on a profile. An image given as a web address is dropped as well, since
Discord would fetch it, and with it whatever an offline game put in the address. Activity updates are limited to five in 20 seconds,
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
