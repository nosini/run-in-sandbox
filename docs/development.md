# Development

This is for working on the sandbox itself. For installing and using it, see
the [README](../README.md).

## Running the tests

The tests are in `tests/` and use Python's `unittest`. They make temporary
homes and captures and launch real sandboxes, so they need what a launch
needs: bubblewrap built with `--overlay`, pasta and `ip` for the
network tests, and GTK 4 with libadwaita for the desktop app's tests. From
the checkout:

```sh
python3 tests/run_parallel.py                     # everything, several at once
python3 tests/run_parallel.py -k discord          # tests with this in their name
python3 tests/test_security.py -v                 # sandbox and launcher checks
```

`run_parallel.py` runs as many tests at a time as there are processors (`-j`
sets another number), and shows what a test printed only if it failed. `-v`
names each test, and `--slowest 20` lists the slowest. The same tests run one
by one, much slower, with `python3 -m unittest discover -s tests`. Without a
desktop, or to keep the desktop app's tests off it, run either on a display of
its own:

```sh
GDK_BACKEND=x11 GSK_RENDERER=gl xvfb-run -a -s "-screen 0 1200x900x24" \
  dbus-run-session -- python3 tests/run_parallel.py
```

Settings in the environment, such as `SANDBOX_SEPARATE_UID` or
`XDG_DATA_HOME`, do not reach the tests: `tests/paths.py` removes them, so
every test file imports it. Tests that share something of the machine's, such
as the range of subordinate uids, are marked with its `takes_turns` and never
run at the same time.

The security tests exercise real filesystem and network isolation, the
seccomp filter and the user-namespace block, environment filtering, the
read-only tools folder and namespace attachment. Display and audio checks
record bwrap's arguments instead of opening windows or playing sound.

They run without the systemd scope, because their private runtime directory
hides the user manager. The exception is the check that commands reach the
game unaltered by `systemd-run`, which uses the real one, and skips when no
user manager is reachable rather than pass having tested nothing.

Tests that need something missing skip rather than fail: the subordinate-uid
backend's tests need `newuidmap` and a range in `/etc/subuid`, the systemd
backend's tests need its [administrator setup](../systemd-backend/README.md),
the live audio test needs `./install.sh --restrict-audio`, the check of
pasta's SELinux domain needs [the policy module](../selinux/README.md)
loaded, and the module's build test needs `checkmodule`. A test run
inside a container usually lacks a recent enough bubblewrap and these
services, so most of the suite needs a real machine or a VM.

The systemd backend has further checks that need root, a dedicated machine
and its administrator setup; [systemd-backend/validation.md](../systemd-backend/validation.md)
describes them: the storage matrix over several filesystems, the render-copy
lifecycle tests, the desktop GPU check and the reboot check.

The optional satellite backend has an integration test using real Xwayland
windows on a private headless Weston. It needs `weston`, `xwayland-satellite`,
`Xwayland`, libX11 and a kernel with Landlock Unix-socket restrictions:

```sh
TEST_SATELLITE=1 python3 tests/test_security.py -v \
  SecurityTests.test_live_satellite_windows_and_internal_socket_isolation
```

It checks window creation and closure, direct desktop Wayland access, and
refusal of connections to satellite's internal Wayland socket through the
actual sandbox. It does not exercise Wine, GPU rendering or desktop input.
The supervisor's startup, failure and cleanup tests in `test_x11_server.py`
also run without a display or bubblewrap.

The satellite fork's popup lifetime regression tests and live Mutter check
are maintained in [nosini/xwayland-satellite](https://github.com/nosini/xwayland-satellite),
alongside the fix. To move to a new fork commit, push it with a new
`sandbox-*` tag, wait for its release, and update `COMMIT`, `TAG` and `SHA256`
in `scripts/get-satellite.sh` from the release's `SHA256SUMS`.

The virtualized GPU's unit tests (`-k virtual`) record arguments and run
the render server's wrapper with stubs, creating a temporary stub ICD when
Mesa's Venus driver is absent so they run in containers and VMs without
`libvulkan_virtio`. Whether games actually reach the GPU through Venus
is for `virtual-gpu/desktop-venus-check.sh`, run in a Wayland desktop
session: it starts a render server of its own and runs vkcube directly and
through Venus, on the desktop and in gamescope with glamor, without it and
behind the DRI3 filter (`--only venus/gamescope-dri3` runs that one alone),
under the project's seccomp filter and Landlock domains, and writes each
run's result and the extensions Venus lacks to `summary.txt`. `virtual-gpu/dri3_open_probe.py` checks whether an X server
hands out a render node through DRI3.

The optional KVM microVM backend lives under `microvm/`:

- `make -C microvm all` builds the freestanding static guest PID 1
  (`sandbox-vm-init`), the guest Venus readiness probe (`sandbox-vm-gpu-probe`),
  and the `libkrun` VMM runner (`sandbox-vm`, requires `libkrun-devel`).
- `./microvm/build-sommelier.sh` builds a pinned ChromiumOS `sommelier` binary
  into `~/.local/lib/sandbox-game/sommelier` with strict `xdg-shell` initial
  configure and fullscreen fallback handling, and with `wl_output.release`,
  which native Wayland games need under gamescope.
- `python3 -m unittest tests.test_microvm -v` runs container-safe unit tests for
  cached initramfs builds, the `ControlSeqpacketBridge`, `sandbox-vm-guest-agent`
  framed attach sessions, host launch records, and scoped `isolation=`
  preferences; Landlock `--unix-connect-only` negative socket tests live in
  `tests/test_landlock.py`.
- `./microvm/test-vm-poc.sh` runs live KVM integration checks on a host or VM
  with `/dev/kvm` and `libkrun1`: host-kernel boot, Venus GPU readiness
  handshake, VirGL/DRM native-context refusal, offline TSI isolation, host-side
  read-only `virtiofs` enforcement, and bidirectional `bwrap` ↔ `microvm`
  capture conversion.

## Venus under gVisor

This standalone test runs a Vulkan client under rootless gVisor with systrap
and no network. The render server and optional gamescope run in separate
bubblewrap sandboxes with GPU access. The gVisor client has no GPU device
nodes. The probes, vkcube and optional game run separately from `sandbox-game`,
whose own `--gvisor` is described under
[gVisor](advanced-isolation.md#gvisor) and [below](#gvisor-in-the-launcher).

gVisor itself runs in a bubblewrap sandbox that holds only the runtime, the
mounts for the client and a folder for logs. Breaking out of gVisor
therefore does not reach the home folder, the network or the desktop's
sockets. It
runs under the `--gvisor` mode of `sandbox-seccomp`, which allows the
namespaces and mounts it needs to start. Landlock forbids mounts, so it
cannot be used there. The render server, X server, gamescope and sound relay
run in sandboxes of their own under the launcher's syscall filters and
Landlock. Everything shares one systemd scope with the launcher's memory and
task limits. A warning appears where the user manager cannot apply them.

On x86-64 openSUSE the build needs Go 1.27.4 or newer, gcc, patch and Python 3.
The test needs bubblewrap, vulkan-headers, vulkan-devel, libvulkan_virtio and
virglrenderer-test-server. For `--display` add xorg-x11-server-Xvfb,
vulkan-tools and libvulkan_lvp. Run as an ordinary user from the checkout.
The build downloads pinned gVisor sources and Go dependencies and puts
the test runtime in a new directory. Keep `gvisor-bin` beside `runsc`.
The pinned module includes prebuilt parts, such as the systrap signal
handler. Its checksum covers them but the build does not reproduce them.

```sh
out="$(mktemp -d)/venus"
virtual-gpu/gvisor/build-runsc.sh "$out"
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --display
```

With a physical GPU, check the device name in the output. To test without
one, add `--lavapipe` to use libvulkan_lvp on the server. That needs read
and write access to `/dev/udmabuf` and also tests descriptor rejection and
mapping permissions with `--dmabuf`. Omit `--display` for offscreen tests
alone. A fence can pass even when mapping a buffer fails, so the readback
test checks every pixel of 32 alternating red and green images. The display
test checks for changing pixels on a private Xvfb screen using XCB and CPU
copies. It does not test Wayland, zero-copy presentation or game performance.

For a visible cube in a Wayland session, install gamescope, Xwayland and
vulkan-tools. With the same runtime, run

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --gamescope
```

Focus the 800×600 window. Space should pause the cube and Space again
should resume rotation. Press Escape within two minutes to finish. A pass
means the client exited successfully. Check the image and input by eye.

With `--gamescope`, only gamescope gets the desktop Wayland socket.
Its private Xwayland runs with DRI3 disabled. The cube renders through
Venus and copies frames over X11. For an automated 60-frame run without
a desktop, use `--gamescope headless`.

To compare the same client without gamescope, replace `--gamescope`
with `--xwayland`. This opens a private 800×600 Xwayland window on the
Wayland desktop. For a larger window add `--size 1920x1080` and give the
game the same resolution. Xwayland uses shared memory (`-shm`) and has no GPU
devices. Only the render server needs GPU access. Both X servers reach the
desktop through a Wayland socket restricted with `security-context-v1`. A
compositor without that protocol gives them its own socket, with a
warning. There is no window
manager inside this window, so use a single-window game. Both display
options require `--dmabuf`.

If runsc exits during startup, add `--debug`. This runs `/usr/bin/true` in
gVisor first, without a display, renderer socket or DMA-BUF support. Failed
tests print excerpts from the runtime logs before cleanup.

Omitting `--dmabuf` leaves the patch off and also works as a comparison
with stock runsc. Expect a failed readback with `vkMapMemory` returning
`-5` when the runtime rejects a DMA-BUF.

The patch adds `--venus-dmabuf` for systrap with `--host-uds=open`.
It affects **every reachable host Unix socket**. Only expose trusted
peers. From those sockets the client accepts DMA-BUFs, memfds and other
regular files on tmpfs, and eventfds. The kernel gives other anonymous
descriptors such as timerfds the same device number, so they pass as
eventfds. The patch makes them non-blocking, since a blocking read would
hang the Sentry. Devices, sockets, pipes, directories and files on disk are
refused.

A buffer can reach the host driver's mapping code and the Sentry can map
its pages for system call copies. The patch checks the DMA-BUF filesystem
type and size, accepts shared non-executable mappings that start at offset
zero, and provides no device ioctl forwarding. After unmapping or faulting
part of such a mapping, the host can see mappings at other offsets inside
the buffer. Children do not inherit the mappings by default, but a client
can change that. It assumes coherent memory. Checkpointing imported buffers
is unsupported.

A second patch, `safecopy-send.patch`, speeds up large socket writes from
such buffers. The Sentry copies device memory before sending it. Without
the patch it copies the whole unsent rest of a frame for every part the
socket accepts, so the cost grows with the square of the frame size. The
patch copies and sends at most 64 KiB at a time and releases the client's
memory map lock in between. It applies to all stream Unix sockets, also
without `--venus-dmabuf`, and to writes from mapped host files as well as
device memory. Each piece carries the client's credentials when the receiver
asks for them, and descriptors go with the first. Another writer's data can
land between pieces. Writes from ordinary memory are unchanged.

Two more patches are for `sandbox-game --gvisor`. `user-files.patch` adds
`--user-files`, for a root folder that is the user's own files rather than a
container image. It refuses connections to sockets found in there, which
`--host-uds=open` would otherwise allow, and leaves access through groups and
ACLs to the host. The Sentry only sees the mode bits, and would refuse a file
that is open to the user through a group or an ACL.

`fault-details.patch` fills in the trap number and error code that Linux gives a
signal handler after a fault. gVisor leaves them at zero
([issue 159](https://github.com/google/gvisor/issues/159)), and Wine tells a
page fault from an illegal instruction by them. Without it, a Windows program
that catches its own memory faults crashes.

Use this test only with trusted programs. Everything in it runs as the user,
and it has none of the launcher's other protections. The GPU driver stays
exposed either way: the render server passes on what the client asks for, and
gVisor maps the driver's buffers.

### gVisor in the launcher

`sandbox-game --gvisor` has bwrap start `virtual-gpu/gvisor/sandbox-gvisor`
where it starts `sandbox-landlock` otherwise. That starts gamescope and the
sound relay under `sandbox-seccomp` and `sandbox-landlock`, and gVisor in a
second bwrap sandbox. The whole sandbox runs under the filter of
`sandbox-seccomp --gvisor`, or `--gvisor-net` with `--net`, which also allows
internet sockets.

- bwrap's `--disable-userns` is left out, since gVisor makes a user namespace.
  So are the empty files over parts of `/proc`: the kernel refuses a new `/proc`
  mount where the one there is partly covered. The game sees gVisor's `/proc`.
- The capture and the game's folder are gVisor's root, entry by entry, without
  `/run`, `/tmp`, `/dev`, `/proc` and `/sys`. Something needed from those has to
  be named to `sandbox-gvisor` with `--socket` or `--share`.
- In gVisor the first process is `sandbox-gvisor --guest`, with the user's files
  mapped to id 0. It makes a user namespace in the Sentry, so that the game
  has the user's id and no capabilities.
- `runsc run` does not pass SIGTERM on. When gamescope's window closes,
  `sandbox-gvisor` closes the first process's input, which then sends SIGTERM to
  every process of the game. What is left after 3 seconds is killed.
- No shared memory reaches the X server, so Mesa copies frames with `PutImage`
  (`MESA_VK_WSI_DEBUG=sw`). In that path `vkWaitForPresentKHR` never returns,
  since Mesa's `x11_present_to_x11_sw` does not report the frame. DXVK uses the
  wait with vsync and vkd3d-proton always, which `DXVK_CONFIG` and
  `VKD3D_DISABLE_EXTENSIONS` avoid. vkd3d-proton applies `VKD3D_FRAME_RATE` in
  the thread that waits, so it has no frame limit here.
- Xwayland attaches a shared memory `wl_buffer` again once gamescope has given
  it back, with the next frame in it. Gamescope copies such a buffer to the GPU
  only the first time (`s_BufferMemos` in `import_commit()`, checked in 3.16.31)
  and shows that copy from then on, so a window flickers between a few old
  frames. `--force-composition` makes no difference, and it needs no gVisor: any
  Xwayland with `-shm` in gamescope does it. For `--gvisor`, `xwayland-no-glamor`
  preloads `virtual-gpu/gvisor/xwayland-fresh-buffers.c` into Xwayland, which
  attaches a new `wl_buffer` over the same memory each time. To check it, paint
  a window in a color that counts frames and compare with
  `gamescopectl screenshot`; the X window's own content is right either way.
- `VN_PERF=no_async_present` keeps Venus from presenting on a thread of its own,
  which can submit to a queue while the game does and crash in
  `vkQueueSubmit2`.

`tests/test_gvisor.py` covers `sandbox-gvisor`, and the `gvisor` tests in
`tests/test_security.py` what the launcher gives it. Neither needs the runtime.
To run `--gvisor` from a checkout, build the preload beside its source:

```sh
cc -O2 -fPIC -shared -o virtual-gpu/gvisor/xwayland-fresh-buffers.so \
    virtual-gpu/gvisor/xwayland-fresh-buffers.c
```

### A native Linux game under gVisor

Use a **trusted x86-64 Linux game** with an X11 Vulkan renderer. Put
`--game` last, followed by the host game folder and the command as it
runs inside gVisor. This runs the game in place of the cube with either
`--gamescope` or `--xwayland`.
The folder appears read-only at `/game`, the game's working directory.
A folder with a Unix socket in it is refused, since the game could connect to
that. Arguments after the program go straight to it.

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --gamescope \
    --game ~/Games/SomeGame /game/SomeGame.x86_64
```

The client gets system binaries, libraries, fonts and X11 data. Its home
is on a private tmpfs. Networking is off and the game is silent by default.
Quit within five minutes. All settings and saves disappear on exit. Games
that write beside their executable may fail. OpenGL can fall back to software.

For playback, put `--audio` before `--game`. This requires the project's
[playback-only audio setup](installation.md) and a running `sandbox-pulse`.
Only its socket is mounted for audio. The probe never falls back to the
desktop's Pulse or PipeWire socket. SDL and OpenAL use Pulse with shared
memory disabled. A relay inside gVisor forwards the byte stream because
the rootless Sentry refuses to send the client's credentials to the host.
A second relay outside passes it to `sandbox-pulse`. The game can connect to
that one directly. It allows 16 connections and drops descriptors.

### Timing Venus and X11 separately

With the patched runsc above, Vulkan headers and `libxcb-devel`, run
this in a Wayland session. The probe needs no game files.

```sh
PATH="$out:$PATH" virtual-gpu/stk-benchmark.py --probe --sizes 800x600 1280x720 1920x1080
```

Each size runs under bwrap and then gVisor. Add `--lavapipe` for the software server.
With `--probe --cached`, the allocation must also be host-cached. Both
variants print the selected readback type, heap and flags. Compare these
before attributing a timing difference to caching.

The first two measurements time a Vulkan image clear
and fence wait, then include a full copy to a host-visible buffer.
These exercise submission and transfer without drawing a game scene.
The copy tests reuse the same buffers and can benefit from CPU caches.

The X11 tests send a full 32-bit image to private Xwayland via XCB
PutImage, then read one changing pixel back to confirm server processing.
They measure no physical display refresh. Compare uploads from ordinary
RAM, directly from mapped Venus memory, and from Venus via an extra
timed copy to RAM. No GPU commands run during these uploads. MB/s uses
one frame's pixel count times four per iteration, even for clears and
multi-step operations. It does not measure bus traffic. After each upload
test, the probe compares the whole last frame on the X server.

### Comparing SuperTuxKart race FPS

Install the openSUSE `supertuxkart` package and use the patched runsc
built above. Run this from a Wayland session with the desktop idle.

```sh
PATH="$out:$PATH" virtual-gpu/stk-benchmark.py --heavy --runs 3
```

The heavy preset requests 1920×1080 with 16 karts, HD textures, particles,
animated characters, 16× anisotropic filtering and 2048 shadows. The Vulkan
renderer can ignore individual effects. Omit `--heavy` for 800×600 with
two karts. Both use Lighthouse, seed 1, Vulkan, sound off and Mesa's shader
disk cache disabled. Use `--seconds 20` for a longer sample. The default is
ten seconds of race time after the countdown.

Compare resolution scaling with `--heavy --modes venus gvisor --sizes
640x360 800x600 1280x720 1920x1080 2560x1440`. Each resolution gets
its own warm-up and results directory. The final table multiplies pixels
per frame by median FPS. A flat pixel rate as resolution increases suggests
a per-pixel cost. This estimate cannot identify which operation dominates.

Each mode runs a warm-up followed by three measured races. The order
rotates each round. Leave the windows open until they close themselves.
Round zero is the warm-up. A failed mode drops out of later rounds and
the script exits nonzero. The microVM needs separate UID disabled.
If the desktop is too small, the game can shrink its window. The
benchmark rejects this warning. In a headless compositor set the
virtual output larger than the requested window before testing.

In SuperTuxKart 1.5 the [profile summary](https://github.com/supertuxkart/stk-code/blob/1.5/src/modes/profile_world.cpp)
counts physics updates. Discard old results based on its average FPS.
The script now collects `--fps-debug` intervals from the
[main loop](https://github.com/supertuxkart/stk-code/blob/1.5/src/main_loop.cpp)
while the race clock is positive. These measure render-loop pacing
including logging overhead. They cannot detect frames dropped during
presentation. Profile mode skips the game's FPS throttle. The benchmark
requests immediate presentation through Mesa and checks for rejection.
An average above 121 FPS rules out a sustained 120 FPS ceiling for that
sample. A slower run leaves that question open.

The results folder contains the command, logs, per-race interval CSVs
and `results.csv`. Average FPS is the sample count divided by elapsed
wall time. The 1% low is the reciprocal of the mean of the slowest 1%
of intervals, rounded up to whole samples. Each race needs at least 100
samples. The output also gives the 99th percentile and longest interval
in milliseconds. Medians exclude warm-ups.

- `direct` and `venus` use minimal bwrap test environments. The former
  exposes the render nodes. The latter uses a private vtest server.
- `gvisor` uses that same server setup with the patched Sentry. These
  three modes use private Xwayland windows with software presentation.
  The percentage compares gVisor with bwrap running Venus. It includes
  differences in filesystem and syscall handling. The race excludes
  launch time.
- `microvm` needs the installed [microVM backend](advanced-isolation.md).
  It creates a capture under `~/game-sandboxes` named after the results
  folder. Its guest uses virtio-gpu, Sommelier, Xwayland and the launcher's
  default CPU and RAM allocation. Treat this as a separate configuration.

Use `--modes direct venus gvisor` to skip the VM. For a software-only
smoke test use `--lavapipe --runs 1`. This skips the VM and needs
`/dev/udmabuf`. Check the printed GPU names before comparing results.

### Running an individual race

For a repeatable Vulkan test with the openSUSE `supertuxkart` package,
run a short automatically driven race.

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --gamescope \
    --game /usr/share/supertuxkart /usr/bin/supertuxkart \
    --render-driver=vulkan --screensize=800x600 --numkarts=2 \
    --track=lighthouse --profile-time=5
```

Check for `Vulkan renderer: Virtio-GPU Venus` with the expected GPU,
a moving race and a nonzero frame count. Exit status zero alone says
nothing about the displayed image. For keyboard control, replace
`--profile-time=5` with `--race-now`. Without a GPU, add `--lavapipe`.

The profiling race can be silent even with a working audio connection.
For a sound check, start a normal race and listen for the countdown
and engines. Quit from the game menu.

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --xwayland --audio \
    --game /usr/share/supertuxkart /usr/bin/supertuxkart \
    --render-driver=vulkan --screensize=800x600 --numkarts=2 \
    --track=lighthouse --no-start-screen
```

To investigate flashing without opening a desktop window, replace
`--gamescope` with `--gamescope headless --check-frames`. The probe
samples a 320×8 strip through the centre of the focused 800×600 X11
window before gamescope composites it. With `--xwayland --check-frames`
the probe samples the private X11 root window instead, so focus changes
are not counted. It requires three or more changes
and reports the number of near-uniform grey, black or white samples
(`flat`), mean RGB changes of at least 64 out of 255 (`brightness-jumps`)
and changes of focused window. It skips initial blank samples and ignores
repeats when counting changes. A scene cut can cause a jump. These counts
cannot measure the desktop frame rate or detect flashes added downstream.

For a comparison with synchronous Venus presentation, use the same
`--seed=1` in both races and put `/usr/bin/env VN_PERF=no_async_present`
immediately before `/usr/bin/supertuxkart` in the second command. The guest
has its own environment.

### Direct3D 11 under gVisor

On x86-64 openSUSE Tumbleweed, add `wine`, `dxvk` and `mingw64-cross-gcc`
to the dependencies above. The same patched runsc runs the Windows probe.

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --xwayland --dxvk
```

The probe cross-compiles a Windows executable, starts Wine in gVisor and
copies DXVK's 64-bit `dxgi.dll` and `d3d11.dll` into a temporary Wine prefix.
The program compiles two shaders and presents 240 frames of a moving
turquoise disk. The window closes automatically. A pass requires a clean
exit and at least ten distinct disk positions in the private X11 window.
Check the DXVK version and the `Found device: Virtio-GPU Venus` line for
the expected GPU. For a test without a desktop or GPU, replace
`--xwayland` with `--gamescope headless --lavapipe`.

For a **trusted 64-bit Windows D3D11 game**, supply the executable as a
path inside `/game`. This skips the cross-compiler. The read-only folder,
five-minute timeout, optional `--audio` and `--check-frames` work as for
native games. Quit from the game menu. Closing the outer Xwayland window
can disconnect the game before it exits.

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --xwayland --dxvk \
    --game ~/Games/SomeGame /game/SomeGame.exe
```

The `--dxvk` test uses system Wine with a fresh prefix on each run. It omits the
32-bit Wine libraries because a 32-bit helper can hang during setup.
Wine may warn about a missing `syswow64\rundll32.exe`. The 64-bit test
can still run. Both Windows modes target 64-bit D3D11 only.

To test a trusted DWProton install, replace `--dxvk` with `--proton DIR`
in either command. Use the directory containing the executable `proton`
script and `files/`. For example, with `PROTON_DIR` set to that directory,

```sh
PATH="$out:$PATH" virtual-gpu/gvisor-venus-check.py --dmabuf --xwayland \
    --proton "$PROTON_DIR" --check-frames --game ~/Games/SomeGame /game/SomeGame.exe
```

This runs `proton run` with its bundled Wine and DXVK. The install is
read-only. The prefix and empty Steam client directory live on the
sandbox's temporary filesystem. Builds that write to their install
directory may fail. DWProton 11.0-20 ran the disk and 3DMinesweeper
under Xwayland with Lavapipe behind Venus. The helper passes the game
as a Wine `Z:` path so DWProton launches it directly. With a Unix path,
its umu.exe helper exited successfully without showing the disk.
FSync and Xalia are disabled. Some background Wine services reported
signal handling errors even on a successful run.

FIFO presentation can stall after the first frame. The Wine helper sets
`dxgi.syncInterval = 0`, caps DXVK at 60 FPS and sets
`VN_PERF=no_async_present`. Both Windows modes use these settings with games too.
Use the frame count only to check rendering.

## Probes for the systemd backend

[`systemd-backend/probes/`](../systemd-backend/probes/) holds standalone
scripts that drive nsresourced and mountfsd directly, without the launcher.
They predate the backend and are kept to check a system's services and the
render copies on their own:

- `access.py` makes two managed namespaces with their own idmapped storage
  and checks socket access through an idmapped folder, the transient peer
  credentials, that neither namespace reaches the other's files, and with
  `--device-dir` a DRM ioctl through a render copy.
- `media.py` runs a real Wayland/EGL client (`media-client.c`) and Pulse
  clients through a managed namespace against a private headless Weston and
  PipeWire graph, using the checkout's playback-only sound configuration.
  `--require-hardware` fails unless EGL renders on the mapped render node.
- `storage.py` checks managed allocation, idmapped mounts, kernel overlay
  copy-up and persistence across two allocations; the other two import it.

Run them as an ordinary user from the checkout, with a fresh, short
`--work-dir` (Unix socket paths are limited in length).

Other notes for developers: [the seccomp allowlist](seccomp-allowlist.md) and
the [systemd backend's setup](../systemd-backend/README.md).

## Findings worth knowing

### mountfsd and nsresourced

- `MountDirectory(mode=root)` maps a single id: the caller's uid, which it
  also uses as the gid. The kernel refuses writes to any inode whose owner or
  group the mapping lacks, even by its owner (`EACCES`, or `EOVERFLOW` on
  rename), so the backend needs the primary group to have the uid's number.
- mountfsd clones only one mount. A folder with another mount between it and
  a folder already delegated needs a delegation of its own.
- Changing to the managed root clears the process's dumpable flag. It has to
  be set again before writing a child namespace's `uid_map`, and before pasta
  can open the launcher's `/proc/PID/ns/net`.
- nsresourced shortens long namespace names, which once made concurrent
  launches collide; the launcher uses short names with the PID in hex.
- nsresourced unregisters a namespace a moment after its last process ends,
  so anything that checks the registry right after a game exits must wait.
- systemd 261.3's write restriction did not hold in a child user namespace:
  a child could create files owned by the transient uid in a folder it was
  never given. 261.4 fixed this, hence the version requirement.
- The write restriction is a BPF program nsresourced loads once per boot and
  keeps pinned under `/sys/fs/bpf/systemd/`. It needs overlayfs loaded first
  (it reads the module's types), and on SELinux systems `sys_admin` for the
  same lookup; otherwise it refuses every overlay mount until reboot.
  Restarting the service doesn't replace it, and deleting the pins leaves the
  old programs attached and the restriction checking stale maps. If it never
  attaches, launches still work but nothing restricts writes, which is why
  a test checks for its `EPERM` (plain permission refusals are `EACCES`).
- Both services take descriptors over Varlink. When SELinux refuses one, the
  kernel drops it silently: the caller gets `ENXIO` and mountfsd's debug log
  says `SCM_RIGHTS truncated`; the audit log shows the cause. Receiving a
  descriptor is checked against its open mode: `read` for `O_RDONLY`, only
  `ioctl` for `O_PATH`. The launcher passes folders as `O_PATH` for that.
- openSUSE's audit rules begin with `-a never,task`, so audit records carry
  no syscall. Remove that rule temporarily to see which call was denied.
- Fedora's policy, which openSUSE's follows, gives mountfsd almost nothing:
  it was permissive until v45.8. Our module's comparison with it is in
  [systemd-backend/README.md](../systemd-backend/README.md).

### Launch time under the systemd backend

systemd-nsresourced serves requests from a pool of worker processes, and each
worker loads its BPF write restriction the first time it registers a namespace or
a mount, at a second or two of CPU. A launch makes one such request for the
namespace and one for each folder it delegates, and a worker is replaced after
five minutes or 64 requests. Two things keep a launch from meeting many cold
workers:

- polkitd looks up the caller's groups for each of a launch's requests, and
  through nss-systemd those lookups reached nsresourced too: 13 per request for a
  user in seven groups. The administrator setup keeps them away from it (see
  [systemd-backend/README.md](../systemd-backend/README.md)).
- When `sandbox-uid` meets a cold worker, it holds an idle connection to
  nsresourced's socket for each other waiting worker, so that the remaining
  requests go to the one just warmed. With ten folders and cold workers, that took
  a launch from 6.8 s to 1.2–1.4 s. It counts workers by their process titles and
  relies on the order they accept connections in; if systemd changes either, it
  only stops helping. Launches take turns with nsresourced, because one holding
  connections would leave another's allocation without a free worker.

`SANDBOX_GAME_TRACE=1`, set for `sandbox-game` or the manager, writes every step of
a launch and the backend's phases, timed, to standard error (the manager's
`lastrun.log`).

### Storage and identities

- The kernel overlay ignores fuse-overlayfs's opaque and whiteout marks
  (`user.fuseoverlayfs.opaque`, `.wh..wh..opq`, `.wh.NAME` files);
  switching a capture to the systemd backend converts them.
- Changing an overlay's upper folder while it is mounted is undefined, under
  fuse-overlayfs and the kernel alike. `sandbox-attach --put` is the
  supported way to change a running game's files.
- Game files owned by another user can be read and new files saved, but
  replacing such a file can fail with `EOVERFLOW`, since its owner is not
  mapped. A copy of the game owned by the launching user avoids that.
- Unit files under `/usr/local` are not available when PID 1 builds the
  boot transaction on openSUSE, where it is a separate subvolume; the
  administrator setup installs its units in `/etc/systemd/system`.

### Display, sound and network

- Through an idmapped folder, a desktop socket needs no ACL; the listener
  sees the game's transient uid as the peer.
- bwrap resolves even `--bind-fd` sources to paths, so a mount point staged
  under a home folder the namespace cannot enter fails. The probes use a
  private tmpfs over `/tmp` for mount points.
- pipewire-pulse answers `SET_CLIENT_NAME` before WirePlumber has let a
  restricted client see its own object; about 1 in 75 short clients of the
  playback-only server then fail with "Protocol error". This is PipeWire's,
  under every backend.
- The playback-only server still lists the sink's `.monitor`; recording from
  it is refused. Test the refusal, not the listing.
- To test that a game cannot reach host addresses, use an address distinct
  from the one pasta copies into the namespace: that one is local to the
  guest, so a refused connection there proves nothing.
- On a VM with only llvmpipe, gamescope aborts with
  `VK_ERROR_OUT_OF_DEVICE_MEMORY` under every backend; GPU checks need a real
  GPU. On a desktop GPU, frames reached the compositor and gamescope as
  DMA-BUF under both the default and the systemd backend.
- MangoHud can crash in its exit handler after mkxp-z closes its Wayland
  connection (exit 134 after "Shutting down."), independent of the sandbox.

### Virtualized GPU

- An Xwayland with glamor, gamescope's too, answers X11 `DRI3Open` with a
  working render node descriptor opened outside the game's domain, so
  Landlock and a missing `/dev/dri` don't stop it. The mode therefore runs
  gamescope's and satellite's Xwayland through `virtual-gpu/xwayland-no-glamor`
  (`-shm`, no glamor or DRI3), and refuses the host's X server.
- Mesa's X11 Vulkan WSI does without `DRI3Open`: when it fails, it takes the
  device to be the server's and presents with `PixmapFromBuffers` as usual.
  `virtual-gpu/xwayland-dri3-filter` (`SANDBOX_GPU_DRI3=1`, split display)
  therefore refuses that request alone, by changing its minor opcode to one
  DRI3 does not have, so the server makes the error and sequence numbers stay
  right. A filter in front of the display socket would not do, since the game
  can connect to gamescope's own: the filter takes over the listening sockets,
  and Xwayland listens on a private one the filter connects to.
- Landlock's Unix-socket right (`RESOLVE_UNIX`) is what keeps the game off that
  private socket, so `SANDBOX_GPU_DRI3=1` is refused without it. Unlinking the
  name before `listen()` does not replace it: an `O_PATH` descriptor opened
  between `bind()` and `unlink()` still connects through `/proc/self/fd`, and
  Landlock does not restrict opening one.
- Descriptors Xwayland sends must be dma-bufs or on a tmpfs (memfds are), by
  `fstatfs()`. The file type alone doesn't tell: an eventfd or a pidfd has none,
  as a dma-buf, and a device node can be on a tmpfs.
- Checked on an RX 9070 XT, under gamescope and satellite: `DRI3Open` is
  refused, vkcube presents over X11 through Venus without gamescope's Vulkan
  layer or `sw`, and `glxinfo` names Zink on Venus as its renderer with no
  Zink variables set. `LIBGL_ALWAYS_SOFTWARE=1` breaks that. Without DRI3 the
  same `glxinfo` gets llvmpipe.
- Gamescope starts Xwayland with `-terminate` and no `-wm`, and connects by
  display name. A helper that connects first and leaves ends the server, so
  the filter's own connection stays until a client has been answered.
- Glamor refuses llvmpipe. To test DRI3 without a GPU, a copy of Xwayland with
  the string `llvmpipe` changed accepts it, on any render node; `DRI3Open`
  then hands that node out. Importing dma-bufs still fails there, as does
  presenting from Venus on lavapipe.
- A pixmap's buffer can go the other way too, from Xwayland to a program that
  uses a window as a texture. `virtual-gpu/dri3_open_probe.py --pixmap` has a
  painted pixmap's buffer sent, gives it back and compares the two. Xwayland
  only makes such buffers with `-rootless`, as gamescope and satellite run it.
  Without a GPU, the changed Xwayland above also needs the card node, since a
  render node refuses to make the buffers; a preload that swaps the two in
  `open()` does. Both requests pass through the filter that way, and on an
  RX 9070 XT under gamescope and satellite.
- Without DRI3, Mesa's X11 Vulkan WSI reports no presentation support for
  Venus, and a program that creates a swapchain anyway leaves its window
  unpainted: a browser-based launcher in split display came up white and
  repainted only what it damaged. `MESA_VK_WSI_DEBUG=sw` presents there,
  with `xcb_put_image` over the X socket (Mesa only looks for MIT-SHM when
  DRI3 is there). The sandbox does not set it: one environment covers the
  whole game, and it would take a Wayland game off dma-bufs as well. The
  split-display runner's X11 driver sets it per process, when the X server
  lacks DRI3 ([dwproton-nikke-split](https://github.com/nosini/dwproton-nikke-split)
  r10, patch 6).
- Without a GPU, Venus over `virgl_test_server --venus` on lavapipe and an
  Xvfb reproduce that: `vkcube --wsi xcb` crashes after Mesa's "No DRI3
  support detected" and runs with `sw`. `Xvfb -fbdir DIR` exposes the screen
  as an XWD file for pixel checks.
- Over vtest, Venus has neither implicit fencing nor external sync. It
  presents from a thread of its own (`vn_wsi[Q,I]`), and every wait is a
  sync-wait request whose returned descriptor the client polls. A
  vkd3d-proton game froze in native Wayland with its `vkd3d-swapchain`
  thread polling such a descriptor, `vn_wsi` idle, the server idle and the
  compositor releasing buffers. `VN_PERF=no_async_present` cured it. To see
  where a frozen game waits, read `comm` and `wchan` under
  `/proc/PID/task/*`; Wine names the game's process after its executable,
  so `pgrep -x NAME.exe` finds it.
- The render server sees every Vulkan driver on the host. Started without
  `VK_LOADER_DRIVERS_DISABLE='*lvp*'`, Zink's software path in the game can
  end up on lavapipe through it.
- A descriptor the launcher hands the render server's wrapper must not stay
  open in it: an extra writer on bwrap's `--info-fd` pipe kept the launcher
  waiting for end-of-file with `--net`, and the game never started. The
  wrapper closes everything from fd 3 once it has started bwrap.
