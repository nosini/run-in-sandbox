# Isolation

What a sandboxed game can and cannot reach, and how that is enforced. `sandbox-game
--check` lists which of these protections hold on a machine. None of this is a
complete security boundary against actively malicious software: the host kernel,
graphics drivers and exposed display services remain shared.

The stronger, optional layers have a page of their own: [a uid of its
own](advanced-isolation.md#a-uid-of-its-own) for each game, and [a virtualized
GPU, gVisor or a microVM](advanced-isolation.md#virtualized-gpu-and-microvm).

## Folders a game can read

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

The same reasoning applies to what the listed folders contain. Where the kernel's
Landlock can restrict it, a game cannot connect to a socket in a listed folder
outside the home folder. In one inside the home folder, or on an older kernel, a
socket stays usable from inside the sandbox, as a named pipe does anywhere.
Folders of game files hold neither.

Under [a uid of its own](advanced-isolation.md#a-uid-of-its-own) a folder also
has to be readable by others, as a game library usually is. Under its systemd
backend a drive mounted inside a listed folder shows up empty; list the drive's
folder as well.

## Environment

The host environment is cleared. The launcher supplies `HOME`, user names, a
fixed `/usr/bin:/bin` search path, private XDG directories,
locale/timezone/terminal settings and the selected display variables. Tokens,
session-bus addresses and loader overrides are not inherited; pass necessary
game-specific settings with `--env KEY=VALUE`. Variables read on the host still
work: the runtime discovery ones (`PROTON_DIR`, `MKXP_DIR`, `KAWARIKI_DIR`,
`NWJS_DIR`, `PGMMV_DIR`, `RENPY_SDK_DIR`, `GODOT_RUNTIME`, `KRKRSDL3`,
`DOTNET_ROOT`), `SANDBOX_TOOLS_DIR`, `SANDBOX_SECCOMP`,
`SANDBOX_SECCOMP_POLICY`, `SANDBOX_SEPARATE_UID`, `SANDBOX_GPU_CARD`,
`SANDBOX_GPU_DRI3`, `SANDBOX_DISPLAY_RELAY`, `SANDBOX_X11_TIMEOUT`,
`SANDBOX_CORE_DUMPS`, `SANDBOX_LOG_LIMIT` and `SANDBOX_DISK_RESERVE`, and
`MANGOHUD=1` still selects the overlay.

## Display access

Under ordinary gamescope mode (the default display, and `--gamescope`) the game
never reaches the desktop's compositor. gamescope supplies a private Xwayland
server, and, with `--wayland`, a Wayland socket of its own. The desktop's
Wayland socket is mounted for gamescope at `/run/host-wayland/wayland-0`, away
from the runtime directory and named only in gamescope's environment, and the
game runs in a Landlock domain of its own below gamescope. From there it may
connect to Unix sockets only where it may write — sound, gamescope's own
sockets, X11 — not to that one; and it can neither ptrace gamescope nor take its
descriptors, to use gamescope's connections instead. So a game cannot go around
gamescope to the desktop: it gets a window, input while it has focus, and
whatever gamescope passes on. The socket restriction needs a kernel whose
Landlock can restrict connecting to sockets (7.2 can; `sandbox-game --check`
says); on an older one the launch warns and goes ahead.

Native `--wayland` without gamescope gives the game access to the desktop's
compositor. The taskbar relay leaves the original socket available inside the
sandbox and provides no additional isolation. This mode exposes no host X socket
or cookie, including for Proton: builds lacking winewayland must use gamescope
instead. `--wayland-x11` explicitly combines direct desktop Wayland access with
gamescope's private X11. Its inner Landlock domain permits connecting to the
desktop's Wayland socket, and nothing else in the folder that holds it, while
still preventing access to gamescope's processes and descriptors. The host X
server remains unavailable. With `--x11-backend=satellite`, satellite and its
Xwayland run above that same inner domain. Their internal Wayland socket is in a
separate directory where the game has no permission to connect, on kernels
supporting the Unix-socket restriction. Satellite bridges clipboard selections
and forwards Wayland interfaces; this is not a claim of equivalent desktop
isolation to gamescope.

Where the desktop's compositor supports Wayland security contexts
(`security-context-v1`: KDE Plasma's KWin does, GNOME's Mutter does not), the
sandbox never gets the desktop's own Wayland socket. The launcher asks the
compositor for a socket of the sandbox's own and mounts that in its place, for
gamescope, satellite and `--wayland` games alike. The compositor marks every
connection made through it as sandboxed: KWin then withholds managing other
windows, fake input, screencasts, reading the clipboard in the background and
making further security contexts, and names the sandbox's windows
`sandbox-game-NAME` whatever they call themselves (see [Taskbar
icons](display.md#taskbar-icons)). The socket lives in a folder of its own in
the runtime directory, and the compositor stops accepting connections on it when
the launch ends. Nothing needs setting up: a compositor without security
contexts leaves things as they were, and one that has them but refuses to make
one gets a warning and the desktop's socket. `sandbox-game --check` says which
this desktop is.

`--host-x11` exposes the host X socket and cookie and does not expose Wayland.
`--headless` exposes neither. No session D-Bus socket is provided. Without it,
GTK cannot read the desktop's settings, so one is passed in: GNOME's title-bar
button layout, read at launch and given to the game read-only through GLib's
keyfile backend, so that title bars GTK draws — NW.js on Wayland, SDL games
using libdecor — have minimize and maximize where the desktop does.

## Devices

`/dev` and its shared memory are private. Graphical modes expose GPU devices
only: the render nodes (`/dev/dri/renderD*`) and any NVIDIA device nodes.
Drawing — Vulkan, OpenGL, Wine — goes through the render nodes; the card nodes
beside them add modesetting, and with it a good deal more of the graphics
driver, for a game to aim at. With `--wayland` they are not there at all. Under
gamescope they are, because nested gamescope refuses to start unless the driver
reports a card node, and it only does when one exists — but nothing in nested
mode opens it, and Landlock refuses anyone who tries. Should a game turn out to
need one itself, `SANDBOX_GPU_CARD=1` hands over all of `/dev/dri`, usable, for
that launch. Host input, camera, sound and terminal devices are not exposed;
controllers requiring raw device access are currently unavailable. Sound goes
through a Pulse socket; see [Sound](#sound). `~/.config/MangoHud` is mounted
read-only under `--mangohud`.

## System files

`/proc` comes from the host, and of `/sys` the part that describes
devices (`block`, `bus`, `class`, `dev`, `devices`: where drivers, Mesa, SDL
and Wine find GPUs, CPUs, input and sensors), as under Flatpak. Not the
cgroup tree in `/sys/fs/cgroup`, which names every app and service running on
the desktop, nor the loaded kernel modules, kernel or firmware.

`/usr` is the host's, read-only, less what lists the installed versions: the
package database (`/usr/lib/sysimage`), the kernels with their symbols and
modules (`/usr/lib/modules`) and `/usr/src` are empty.

`/etc` is the sandbox's own, read-only, holding only what games and their
runtimes read from the host's: the dynamic loader's configuration,
`alternatives`, `os-release`, the time zone, fonts, CA certificates and the TLS
libraries' settings, the graphics drivers' registries (`vulkan`, `glvnd`, `egl`,
`OpenCL`, `drirc`, `nvidia`), ALSA's and OpenAL's settings, udev's for
controller detection, and the Java, Mono and .NET configuration of the
distribution's runtimes. The full list is `ETC_KEEP` in `src/sandbox-game`.
Everything else there — the host's accounts, `fstab`, SSH host keys, and the
configuration of everything else installed, now and later — is absent. `passwd`
and `group` hold only root, nobody and the player (without the real name the
host's entry may carry), and `nsswitch.conf` looks up in those files and DNS
alone. `hosts` is the host's (see [Private hosts
file](#private-hosts-file)), `resolv.conf` points at the network's
forwarder under `--net` and is absent without it. A link into `/usr` stays a
link; one that leads elsewhere brings only its target. A game that needs
something more from the host's `/etc` can be given it with `--ro /etc/NAME
/etc/NAME`. Should building this `/etc` fail, the game does not start: there is
no falling back to the host's.

## Machine identifiers

What `/proc`, `/sys` and `/etc` show leaves out what identifies the machine.
Each game gets a `machine-id` of its own (which engines such as Unity turn into
a device ID), stable across launches; the hostname is `localhost` and the boot
ID is fresh every launch. MAC addresses, disk, NVMe, USB and battery serials,
the Bluetooth addresses of controllers and other wireless devices, monitor EDIDs
(which carry the monitor's serial number), Thunderbolt device IDs, partition
UUIDs, LUKS and LVM volume UUIDs, the kernel command line (which tends to name
the root filesystem by UUID), the loaded module list and the kernel's
configuration read as empty. Batteries
of wireless devices are left out, since those are named after the address, while
a laptop's own stays visible. The filesystem does not answer when asked for its
UUID or label.

That list covers what is known, not everything. A wireless device's address is
still in the names some links in `/sys/class/hwmon` and `/sys/class/wakeup` point
to, and a device connected while a game runs is not covered until the next
launch. `statfs()` gives a number derived from the filesystem's UUID on btrfs,
`/proc/self/mountinfo` names the disk's volume and the folder of the sandbox, and
the sound server tells its clients the real hostname, unless it is the one of
`install.sh --restrict-audio` with systemd 258 or later. Names of network cards, USB
devices and the mainboard are not hidden either.

A sandbox made by a version without this keeps seeing the
real machine-id, in case the game keyed its saves to it. To give it a fresh one,
write 32 random hexadecimal digits into its `machine-id` file:

```sh
tr -d - < /proc/sys/kernel/random/uuid > ~/game-sandboxes/<name>/machine-id
```

Deleting the file does not do that: in a sandbox that holds data, the next launch
copies the real one back.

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
  private (`fc00::/7`) and link-local space, multicast and broadcast, ranges
  nobody has on the internet (`240.0.0.0/4`, `fec0::/10`), every
  address this machine has, and the whole network behind each network card, IPv6
  prefixes included: each card's own networks and those it has a route to
  directly. Around each public IPv6 address or network of a card the whole `/48` is refused,
  the most a provider hands out to one home, so that other networks of the home
  (VLANs) are covered too. A refused IPv4 address is refused as well by the
  IPv6 addresses that lead to it through NAT64 (`64:ff9b::/96`; the local
  `64:ff9b:1::/48` entirely) and 6to4. So neither the LAN, the router at its LAN address nor
  a service listening on this machine is reachable; the router's public address
  needs [naming](#refusing-more-addresses). The game cannot lift the rules: they sit in
  a namespace it has no privileges over. Tunnels (a VPN, a proxy in tun mode such
  as mihomo) are left open beyond this machine's own address on them, since what
  lies behind one is the internet. A fake-IP proxy that hands out private IPv6
  addresses for ordinary sites (mihomo's `fake-ip-range6`) needs that range let
  through: `--allow-lan fdfe:dcba:9876::/64`, say, or the same in the
  preferences.
- The CA certificates are mounted too, wherever the distribution keeps them,
  so HTTPS can be verified.
- DNS goes to `169.254.1.1`, which `pasta` forwards to the host's usual resolver —
  whether that is `127.0.0.53` or the router. Only DNS gets through to that
  address. That resolver, the first IPv4 nameserver in `/etc/resolv.conf`, is
  also named on `pasta`'s command line (`--dns-host`), so a proxy that routes
  by process can tell which game a lookup came from.
- The sandbox waits for all of that before the game starts, and if any step
  fails the game does not start at all.

What it does not do: stop the game talking to whatever it likes on the internet,
or sending off what it can read — its own capture folder and the hardware
details it can see, less [the identifiers that are
hidden](#machine-identifiers). Give it to games that need it, not by
default.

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

Neither reaches this machine itself, even by name. The addresses it has when
the game starts stay blocked even when an allowed address or network includes
them. With `--lan`, a temporary IPv6 address it takes on later is not among
them; restarting the game adds it.

### Refusing more addresses

Most routers answer their own network on their public address as well, admin page
included, and nothing on this machine tells that address from the rest of the
internet. `lan_block` in the [preferences files](configuration.md#preferences-files)
names addresses and networks to refuse besides the ones above:

```ini
lan_block=203.0.113.7, 2001:db8:ffff::/64
```

In `defaults` it holds for every game with internet, however it is started; a
game's own file can replace the list. It stays in force with **The whole LAN
too**, while **LAN addresses allowed anyway** goes before it. An entry that is
not an address or a network stops the launch. A public address that changes has
to be updated here; closing the router's admin page to its own network, where the
router can, needs no upkeep and protects against every other program too.

The addresses are read when a game starts. A network joined while it runs, such
as another Wi-Fi network, is refused only as far as the private ranges and the
rules already made cover it.

The `/48` can also hold other customers of the same provider. A game cannot
reach those over IPv6, which only matters to one that connects players directly;
`--allow-lan` opens an address in it.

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

### Proxies that route by process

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

#### Rules for single Windows programs

Because the host proxy only sees `pasta`'s executable, process-name rules apply
to the whole sandbox, including launchers and helpers; upstream mihomo (like
other host proxies) cannot tell individual Windows programs inside Proton apart.
When per-`.exe` rules are needed, an optional companion setup pairs two separate
projects maintained alongside this one:
[socketowner](https://github.com/nosini/socketowner)'s [Wine
observer](https://github.com/nosini/socketowner/blob/main/wine/README.md) tracks
which Windows program opened each connection through the sandbox's `pasta`
without changes to Wine, and a [mihomo fork with socketowner
support](https://github.com/nosini/mihomo/blob/main/docs/socketowner.md) adds
`WINE-PROCESS-NAME` and `WINE-PROCESS-PATH` rules (and their `-REGEX` and
`-WILDCARD` forms) that match against those lookups. The observer has to be
running on the host before the game starts, by hand or through the unit in
[hardened-proxy-service](https://github.com/nosini/hardened-proxy-service)
(under its SELinux policy, [the policy module for
`pasta`](#confining-pasta-with-selinux) is required so the observer can read
`pasta`'s command line for DNS attribution). For example, to let one program out
and refuse the rest of the sandbox:

```yaml
rules:
  - AND,((PROCESS-NAME-REGEX,^some-game-pasta(\.avx2)?$),(WINE-PROCESS-NAME,game.exe)),DIRECT
  - WINE-PROCESS-NAME,updater.exe,REJECT
  - PROCESS-NAME-REGEX,^some-game-pasta(\.avx2)?$,REJECT
```

A connection the observer cannot attribute matches no `WINE-*` rule, so it
falls through to the sandbox-wide rule after them; a rule refusing a Windows
program has to come before any broader rule for the same pasta.

### Confining pasta with SELinux

Unlike the game itself — which is already confined by bubblewrap, Landlock and
seccomp — `pasta` runs outside the sandbox on the host, directly handling raw
network traffic from the untrusted game namespace. On SELinux systems
(openSUSE, Fedora), `passt`'s own policy normally confines the packaged `pasta`
binary, but copying it into `$XDG_RUNTIME_DIR/sandbox-game/` for per-game names
loses that executable label and leaves the copies running unconfined with full
access to the user's files. Giving `pasta` its own domain also keeps confined
host tools narrow: for example, `hardened-proxy-service`'s SELinux policy for
`socketowner`'s Wine observer only needs to read `/proc/<pid>/cmdline`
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
[`selinux/`](../selinux/README.md) for what the domain allows and why.

## Sound

By default a game gets the desktop's own PipeWire and Pulse sockets, and with
them everything a sound server client can do: record every microphone and
everything playing (a "Monitor of …" source), change volumes, and **load Pulse
modules**, which pipewire-pulse runs with its own rights outside the sandbox.
`module-rtp-send`, `module-tunnel-sink` or `module-roc-sink` would carry audio —
or anything encoded as audio — to any address on the network, from a game that
has none; `module-native-protocol-tcp` would open the sound server to the LAN.

### Playback only

`./install.sh --restrict-audio` makes sound playback only:

- **A sound server of the games' own.** A second pipewire-pulse,
  `sandbox-pulse.service`, with one socket and module loading switched off —
  that switch only exists for a whole server, and the desktop's may want it.
  Everything connecting to it gets an access class of its own,
  `sandbox-game`. The game gets this socket alone, where Pulse clients look
  for one, and no PipeWire socket.
- **That server confined as well.** Every game talks to it, and it runs outside
  their sandboxes. systemd keeps it from the network, devices, the home folder
  and most system calls; it sees PipeWire's configuration and socket and its own
  folder. Landlock keeps it from signalling other processes, reading what
  `/proc` says about them, and connecting to any socket but PipeWire's and the
  system bus, where RTKit gives it realtime priority. Without unprivileged user
  namespaces it does not start. The real hostname, which a game can ask it for,
  is hidden from systemd 258 on.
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

`./install.sh --restrict-audio` needs PipeWire 1.6.6 or later. Before that
version a Pulse client can overwrite its `pipewire.client.access` property
(CVE-2026-5674), which bypasses the `sandbox-game` access class and every rule
above. `install.sh --restrict-audio` warns while still installing it, since no
restriction would be worse, and `sandbox-game --check` reports the running
version.

While that server is not running, games have no sound, rather than the
desktop's own sockets back; a warning at launch says so, and
`systemctl --user restart sandbox-pulse` starts it again.

#### Remembered devices

The server also leaves the title (`media.name`) off every game stream.
WirePlumber remembers which device each stream was moved to by the stream's
title where it has no application name — and the nodes pipewire-pulse makes
have none by the time it looks. NW.js titles its stream "Playback", as every
Chromium browser does, so moving the game moved the browsers with it. Without a
title, WirePlumber keys the game by its node name: for NW.js the game's folder
name, so each game remembers its own device. Mixers show such a stream by its
application name alone.

#### The sample cache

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

#### Installed files

The setup consists of `~/.config/pipewire/sandbox-pulse.conf`,
`~/.config/systemd/user/sandbox-pulse.service`,
`~/.config/wireplumber/wireplumber.conf.d/60-sandbox-audio.conf`, and
`deny-restricted-capture.lua` and `sandbox-access.lua` in
`~/.local/share/wireplumber/scripts/sandbox-game/`, all from `audio/` in this
repository.

## User namespaces

`bwrap --disable-userns` stops the game from creating a user namespace of its
own. Unprivileged user namespaces are among the most commonly exploited ways
into the kernel: inside one, a process holds every capability, which puts
netfilter, mounts and much else in reach. bwrap checks that the door is shut
before it starts the game.

## Seccomp filter

`sandbox-seccomp` compiles the filter on every launch, and bwrap installs it.
It starts from Flatpak's denylist, which Steam, Proton and Chromium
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

Where the families are filtered, so are the protocols within them, for the same
reason: over IP only TCP, UDP and ping, over netlink only routing and device
events. SCTP, MPTCP, SMC, L2TP and the other netlink protocols fail with
`EPROTONOSUPPORT`, which programs that try MPTCP first take as the sign to use
TCP. Kernel TLS and other add-ons to a TCP connection (`TCP_ULP`) are refused
too.

### When a game breaks

If a game breaks and the filter is a suspect, choose **Seccomp mode → Log
only** in its preferences, or run it once from the shell with
`SANDBOX_SECCOMP=log` when no saved mode overrides it: every rule then logs
instead of blocking. Only the game's filter does: those of the render server and
the microVM's host process go on refusing. With auditd running, count the hits with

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

### Allowlist

**Seccomp filter → Allowlist**, or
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
real sound or actual games. [The seccomp allowlist](seccomp-allowlist.md)
records what was covered and how the list was chosen. If a game fails under it
and works without it, that is worth a report.

## Landlock

The mounts decide what a game can reach; Landlock then holds it to the same from
inside, a second lock on the same door. `sandbox-landlock` runs as the first
step of the game's command, restricts itself to the sandbox's own mount plan —
writable mounts read-write, read-only ones read-only, the root for listing only,
taken from the `bwrap` arguments so the two cannot drift — and then starts the
game, which inherits that along with everything it starts. Where the kernel
supports it (Landlock ABI 6), signals and abstract Unix sockets are scoped to
the game's own processes as well. What this adds is refusal of anything that
reaches past the mounts anyway: a file descriptor from outside, reopened through
`/proc/self/fd/N`, or a slip in the mount plan. The one such file allowed is the
game's own output: `echo … >/dev/stderr` reopens the launch log or the terminal
that way, so whatever stdin, stdout and stderr point at stays open to it, no
further than each descriptor goes: read only if it was opened for reading,
written only if for writing — the log is written, never read back — and no
ioctls on a terminal reopened so. `/dev/console`, where bwrap puts the terminal
a game was started from, gets no rule of its own. On a kernel without Landlock
the game starts regardless, with a warning — unless it requires Landlock (see
[Required protections](#required-protections)).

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

## Runtime downloads

`sandbox-get-runtime`, which Sandbox Manager uses for its downloads, runs as
the user, outside any game's sandbox. It downloads files itself, but leaves
reading the archives (Godot's export templates and Ren'Py's SDKs) to a second
process in a sandbox of its own. That process can write to
one new, hidden folder in `~/.local/share` and read the system's `/usr`. It has
no home folder and no network: for Godot, whose archive is read in parts, it
asks the first process for each part. The games' seccomp filter and Landlock
apply to it as well.

Afterwards the first process checks the result again: only plain files,
folders and links that stay inside, nothing setuid or writable by others. Only
then does it move the folder into place. An unpacker that stops answering is
ended after 15 minutes.

`gpgv` and `openssl`, which check the signatures on Ren'Py's and KiriKiri's
downloads, run in the same kind of sandbox. They see only the key, the signed
text and the signature, and can write nowhere. That protects the user's files
from a flaw in either program. It does not make a signature more trustworthy:
a checker that was taken over could still call a forged one valid.

If bubblewrap is missing or cannot start, nothing is unpacked or verified, and
the download is not installed. On a kernel without Landlock they go ahead,
since bubblewrap still confines them. KiriKiri's engine is a single file,
copied into place as it is, so there is nothing to unpack; one installed from
a file or URL has no signature to check either.

## Memory, CPU and task limits

The sandbox runs in a transient systemd scope,
`sandbox-game-<name>-<pid>.scope`, capped at 80% of RAM, half the swap, 4096
tasks, and all but one core's worth of CPU time. That turns a leak or a fork
bomb into a dead game instead of a frozen desktop, leaves the rest of the desktop a core however hard
the game (or a miner hidden in it) works, and gives the user a handle on it:

```sh
systemctl --user list-units 'sandbox-game-*'
systemctl --user status sandbox-game-<name>-<pid>.scope   # memory, CPU and task use
```

All running games together get the same amounts of memory, swap and CPU time as one,
and 8192 tasks: their scopes sit in `app-sandboxgames.slice`, which has limits of
its own.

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

## Disk space

What a game writes has no size limit. While it runs, `sandbox-game` watches the
free space on the disk that holds `~/game-sandboxes`. With less than 1 GiB left it
pauses the game, whatever program is filling the disk, and says so in a
notification; once there is room again the game goes on where it was. Nothing is
lost, and `sandbox-game --stop` still ends it. Without a systemd user manager
there is only the notification.

`SANDBOX_DISK_RESERVE` sets another amount in MiB; 0 turns this off. A game
started with less than twice that amount free starts with a warning, and one
started with very little is paused once half of it is gone.

## Game output

When a launch's output goes to a file, as the manager and the file manager do
with `lastrun.log`, the game writes to a pipe and never holds the file itself, so
it can neither empty the log nor fill the disk with it. The log keeps the first
16 MiB and, once the game has ended, the last MiB of what came after that.
`SANDBOX_LOG_LIMIT` sets the size in MiB; with 0 the game gets the file, with no
limit. Output to a terminal or a pipe is passed on unchanged.

## Crashes

When a program crashes, the kernel starts the host's crash handler, usually
`systemd-coredump`, as root and outside the sandbox, to read the crashed
program's memory and store a copy. A game decides what is in that memory.
Everything `sandbox-game` starts therefore runs with a core size limit of one
byte, which tells the kernel not to start the handler; at 0 it would still start.
The game can neither raise the limit nor lower it to 0. Changing it appears to
work, so that a start script with `ulimit -c 0` in it goes on.

So there are no core dumps of games. `SANDBOX_CORE_DUMPS=1` leaves the limit as it
was for one launch, to look into a crash. Where the core size limit is 0
already, for the whole session, it cannot be raised to one byte, and the handler
starts as it does for any other program.

## Chromium's own sandbox

RPG Maker MV/MZ runs with Chromium's own sandbox switched off (`--no-sandbox`).
It gives up nothing: Chromium builds that sandbox from the user namespaces
forbidden here, and a page with Node.js in it could not be sandboxed anyway,
since it can open files and start programs. NW.js 0.110 runs the same without
the flag — none of its processes carry a seccomp filter beyond this one — so
it is passed only so that no build goes looking for a setuid helper.

## Required protections

Where a protection cannot be had — no Landlock in the kernel, no memory
controller delegated, no playback-only sound server — a game normally starts
anyway, with a warning. A game can instead *require* protections, and is then
refused, with what is missing and what would help, before anything of it runs.
The preferences window has a switch for each (**Required protections**),
`require=` in the [preferences file](configuration.md#preferences-files) holds
them, and `--require LIST` adds to them for one launch:

| Requirement | The game cannot … | Needs |
|---|---|---|
| `landlock` | reach past its mounts | Landlock in the kernel; not with `--gvisor` |
| `scoped` | signal, or connect to abstract sockets of, anything outside its own Landlock domain | Landlock ABI 6 (Linux 6.12) |
| `private-display` | reach the desktop's display server | a private display (the default gamescope, or `--headless`), not `--host-x11`, plain `--wayland` or split display; and a kernel whose Landlock can restrict connecting to sockets |
| `limits` | take more than 80% of memory, half the swap, all cores or 4096 tasks | the memory, CPU and pids controllers delegated to the user manager, each limit verified in force |
| `audio` | record, or load sound server modules | `./install.sh --restrict-audio`; no sound at all also qualifies, as under a uid of its own or while that server is not running |
| `seccomp` | make the calls the filter blocks | not `SANDBOX_SECCOMP=log` |
| `offline` | reach any network | no `--net` |
| `pasta-domain` | get past `pasta`, which connects it to the internet, into the user's session | `sudo ./install.sh --selinux` and SELinux enforcing, or no `--net` |
| `allowlist` | make any call the [allowlist](seccomp-allowlist.md) does not name | `seccomp_policy=allowlist`; not with `--gvisor` or `--microvm` |
| `separate-uid` | act as the user | `separate_uid=1` or `systemd`; not with `--microvm` |
| `virtual-gpu` | open the GPU's device nodes | `--virtual-gpu`, `--gvisor` or `--microvm` |
| `microvm` | reach the host's kernel directly | `--microvm` |

`all` stands for the first six, which need no choice that rules out another. The
others hold a game to a choice made for it: `isolation=microvm` alone is passed
on by the manager and the file manager, while a launch by hand without
`--microvm` only warns; with `require=microvm` it is refused. A game's own `require=` replaces the defaults'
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

## Keeping games from starting outside the sandbox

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
