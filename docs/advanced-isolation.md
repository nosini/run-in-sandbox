# Stronger isolation

Optional layers beyond the [default isolation](isolation.md): a separate user id for
each game, and keeping the game away from the host's GPU driver, or its kernel too.
They are off by default.

## A uid of its own

By default a game runs as the desktop user. Its own mounts, process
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
  change made straight in `overlay/rw/` while the game runs it may not see
  before it restarts, as `fuse-overlayfs` keeps what it has read;
  `sandbox-attach --put` (see [Attaching to a running
  game](usage.md#attaching-to-a-running-game)) makes one it does. A file *moved*
  in from elsewhere keeps its own permissions, which the game can read but not
  change in place; copy it in instead, or it is handed over at the next launch.
  For anything else, **Separate uid backend → None** gives the files back on the
  next launch (`SANDBOX_SEPARATE_UID=0` also does, with no saved choice), or run
  a command as the owner of both the user and the sandbox:

  ```sh
  ~/.local/lib/sandbox-game/sandbox-uid run ~/game-sandboxes/NAME -- rm ~/game-sandboxes/NAME/home/some-file
  ```

- The game's own folder and Proton's are shown through `fuse-overlayfs`
  rather than the kernel's overlay, which cannot copy up a file that belongs
  to the user for a uid that is not theirs. Reading game files is slower through it.
  The `fuse-overlayfs` process runs as the sandbox's user, with no network,
  but outside the seccomp filter and Landlock.
- The desktop's Wayland socket and the playback-only sound server are opened to
  the sandboxes with an ACL entry for one group that all of them share. With
  `--host-x11`, the desktop's X11 socket is opened to that sandbox alone, and
  closed again when the game ends. The desktop's full PipeWire and Pulse sockets
  are not bound in at all: without `install.sh --restrict-audio` the game has no
  sound.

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
systemd-mountfsd mounts the user's folders for it idmapped, showing their files
as the game's. So the capture stays the user's on disk: `ls -l` shows them as
the owner, with no ACL entries, and a save is edited as anywhere else. The
game's folder and Proton go through the kernel's overlay, not `fuse-overlayfs`.
Reading game files avoids the FUSE overhead, and edits made straight in
`overlay/rw/` usually show up in the running game immediately. For reliable live
updates, use [`sandbox-attach
--put`](usage.md#changing-files-in-the-games-folder). There is no
`/etc/subuid` range and no `newuidmap`.

The game still runs as a uid that is neither the user's nor another sandbox's, a
different one at every launch. Only what the sandbox binds in is shared with it:
the capture, the game's folder, Proton, the launcher's helpers, and from the
user's runtime folder only the Wayland and sound sockets, and with the
[virtualized GPU](#virtualized-gpu) the render server's. Each is bound from a
per-launch folder that holds nothing else, under `sandbox-game-sockets/` or
`sandbox-venus/` in `$XDG_RUNTIME_DIR`. Everything else of the user's stays as
closed to it as its permissions make it.

The setting sticks to a capture, as `1` does. Switching a capture between
`1`, `systemd` and `0` keeps its files: from `1` they are given back to the user
first, and the replaced folders `fuse-overlayfs` marked in `overlay/rw/` get the
kernel's mark as well. The old subordinate uid's ACL entries are removed
before that uid is released.

It needs systemd 261.4 or later, on SELinux systems a policy module for the two
services, and for the GPU copies of the render nodes that an administrator's
helper keeps for each allowed user. On openSUSE Tumbleweed, `sudo ./install.sh
--systemd-backend "$(id -u)"` installs that setup. Its explicit administrator
install/removal modes are separate from the ordinary per-user install: see
[`systemd-backend/`](../systemd-backend/README.md). From systemd 263, the
folders a sandbox writes to, such as its capture, must be on btrfs, ext4, xfs,
f2fs, vfat or tmpfs; NTFS, exFAT, ZFS and network file systems are refused at
launch. Folders it only reads, such as the game's own folder, can be on any file
system.

`--net` works as with the other backends, with the same rules. The game's
network belongs to the sandbox's namespace rather than to bwrap's, and pasta
runs as the sandbox's transient uid too. `sandbox-attach`, including `--put`,
works as with the other backends. Use `--put` to change a live overlay; editing
`overlay/rw/` directly is not guaranteed to reach the running game. `sandbox-uid
run CAP -- CMD...` runs the command as the user, since the capture already
belongs to them. Both delegation workers must report the same stable version,
261.4 or later; an unavailable or unsupported backend stops the launch before
changing the capture. With a single user id mapped on files, what the game
creates gets the user's uid as its group id too. The user's primary group must
have their uid's number, and the files the game writes to, connects to or copies
up must belong to it: the kernel lets no one write to a file whose group the
mapping lacks. Other layouts are refused before changing a capture, naming the
folders to regroup; see [The account's
group](../systemd-backend/README.md#the-accounts-group).

#### Launch time

A launch takes a little longer than under the other backends, by up to a few
seconds for the first one in a while: systemd-nsresourced's worker processes load
their BPF write restriction the first time each is used. The administrator setup
and `sandbox-uid` both keep the number of cold workers a launch meets low; see
[the development notes](development.md#launch-time-under-the-systemd-backend).

## Virtualized GPU and MicroVM

These modes keep the game away from the host's GPU driver. The virtualized GPU
moves driver access into a process of its own. gVisor adds a kernel in a
process, which answers the game's system calls, and the microVM a virtual
machine with a whole kernel. All cost speed, and none is on by default. For a
game that is not trusted, the microVM is the strongest of them.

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
`sudo zypper in libvulkan_virtio virglrenderer-test-server`), Landlock ABI 6, and
`./install.sh` for the Xwayland wrapper it uses under gamescope and satellite.
`sandbox-game --check` says whether all of that is there.

#### What it covers

- **Vulkan only.** DXVK and vkd3d-proton games are Vulkan underneath, and can
  run this way; see the known problems below. OpenGL has no way to the GPU
  without a render node, so OpenGL programs — many launchers, NW.js, mkxp-z, the
  PGMMV player — draw on the CPU instead. The exception is X11 programs in
  split display with **X11 windows can use the GPU too** (`gpu_dri3=1` or
  `SANDBOX_GPU_DRI3=1`); see [Split display](#split-display).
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
node anyway, and with `SANDBOX_GPU_CARD=1`. Under gamescope and satellite,
their Xwayland runs without glamor for the same reason: X11 programs inside
then draw on the CPU, while Vulkan still reaches the GPU.

It works with either [separate uid](#a-uid-of-its-own). The game then connects
to the render server as its own uid, while the server keeps running as the
user. Under the systemd backend, only gamescope, and Xwayland with **X11
windows can use the GPU too**, still need the administrator's copies of the
render nodes; the game and the render server do not.

#### Split display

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

**X11 windows can use the GPU too** in the preferences (`gpu_dri3=1`) lets those
X11 windows use GPU buffers instead, with any runner. On the command line, for a
game with no saved choice, `SANDBOX_GPU_DRI3=1` on the host does the same:

```bash
SANDBOX_GPU_DRI3=1 sandbox-game --virtual-gpu --wayland-x11 --proton ~/Games/SomeGame /game/launcher.exe
```

Xwayland then keeps glamor and DRI3, behind a filter that every X11 program's
connection goes through. The filter refuses the one request that hands out a
render node, `DRI3Open`, and disconnects a program that would be sent a
descriptor of anything but a buffer or shared memory. The kernel must support
Landlock's restriction of Unix sockets, or the launch is refused: without it, a
game could connect to Xwayland around the filter. The game's own connection to
the GPU stays the render server's socket. 64-bit X11 OpenGL programs can use the
GPU through it as well: with DRI3 there, Mesa runs OpenGL on top of Vulkan
(Zink) instead of drawing on the CPU.

It is off unless set, because it gives a game more to attack. X11 programs'
drawing then runs through the GPU driver inside Xwayland, which is outside the
game's Landlock domain. Under gamescope, the render nodes were already within
reach there; under satellite, they are added to that domain. Where Xwayland
cannot use the GPU, it goes on without DRI3, as when the setting is off. The
setting does nothing outside split display with the virtualized GPU.

#### Known problems

As tested with Mesa 26.2 on an RX 9070 XT:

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

So this mode is for games that are light on the GPU, or ones to keep from the
kernel driver at some cost in speed. A game that runs badly is better off
without it.

#### The render server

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

### gVisor

With **gVisor with virtual GPU** in the preferences (`isolation=gvisor`,
`--gvisor`), the game runs under [gVisor](https://gvisor.dev). A process of
gVisor's, the Sentry, takes the game's system calls and answers them itself, so
the game hardly reaches the host's kernel. The GPU is virtualized as above.
Saves, Proton prefixes, sound, `--net`, `--ro`, Discord and gamescope work as
usual, and the capture is the same one the other modes use.

It needs a build of gVisor with this project's patches, and what the virtualized
GPU needs. Building takes Go 1.27.4 or later, gcc, patch and Python 3 on x86-64
(openSUSE: `sudo zypper in go gcc patch`), and downloads gVisor's source and the
Go modules it uses:

```sh
./install.sh --gvisor
```

**It gets no updates by itself.** The source is pinned to one version, and fixes
in later ones arrive only when this project moves to one and `./install.sh
--gvisor` is run again. An ordinary `./install.sh` says when the installed build
no longer matches the project. `sandbox-game --check` shows the version on its
`gvisor` line.

#### What protects what

gVisor runs in a second bubblewrap sandbox inside the usual one. That one has
the game's files, the render server's socket and the sockets the launch gives
the game. gamescope and the sound relay run outside it, each under the usual
syscall filter and Landlock. A game that breaks out of gVisor finds no GPU
device, no desktop socket and no gamescope to attack, but it does reach the
host's kernel: through a syscall filter that has to allow namespaces, mounts and
`ptrace` for gVisor, and without Landlock, which would refuse those mounts. By
default it is then also still the user. [A uid of its own](#a-uid-of-its-own)
changes that and works with both backends, so it is worth turning on here.

The render server stays exposed as it is with the virtualized GPU alone, and
gVisor maps the GPU driver's buffers for the game.

#### What does not work

- **32-bit programs**, including 32-bit Windows games and launchers.
- **Wayland and host X11.** The game gets gamescope's private X display, or none
  with `--headless`.
- **`sandbox-attach`**, and so Cheat Engine and `--put`.
- **Sound without the playback-only server** (`./install.sh --restrict-audio`).
  The desktop's own sound sockets are never given to the game.
- **`require=landlock`, `all` and `allowlist`**, which refuse the launch.
- **`SANDBOX_GPU_CARD=1`.**

#### Frames

Every frame is copied to the X server through the CPU, which costs more the
larger the window is. Mesa does not hold such frames back to the display's rate,
and never reports them as shown, which DXVK and vkd3d-proton would wait for. The
launcher turns those waits off, so vsync has no effect in Windows games:

- Direct3D 8 to 11 games are limited to the refresh rate of gamescope's display.
  `--env DXVK_FRAME_RATE=N` sets another limit and `0` none.
- Direct3D 12 and native Vulkan games are not limited. Use the limit in the
  game's own settings, or MangoHud's.

A `DXVK_CONFIG` given with `--env` is added to the launcher's own.

### MicroVM

With **MicroVM with virtual GPU** in the preferences (`isolation=microvm`, CLI
`--microvm`), the game runs inside a KVM microVM driven by `libkrun` rather
than directly on the host kernel. The guest boots the host's own kernel image
(`/usr/lib/modules/$(uname -r)/vmlinuz`) with a minimal cached initramfs built
automatically on demand under `~/.cache/sandbox-game/`.

Key properties:

- **Independent host confinement domains.** The VMM (`sandbox-vm`) and external
  `virgl_render_server` run in separate host `bwrap` + `sandbox-landlock`
  domains (`--unix-connect-only`). The VMM never sees GPU render nodes or
  PipeWire. Of the desktop's sockets it gets two, for the guest's windows and
  sound: one display socket (gamescope's, where that is used) and the
  playback-only sound server's. With `--discord full` it also gets that of the
  filter in front of Discord's. The render server never sees `/dev/kvm`, game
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
  isolation matter more than peak frame rate. Games whose anti-cheat refuses
  virtual machines, such as NIKKE, do not start. `--virtual-gpu` isolates the
  graphics driver without one.
