# Systemd backend validation

The backend remains opt-in. Storage and namespace tests cover several
filesystems, accelerated graphics and real games ran on a desktop GPU, and boot
ordering passed a desktop reboot check.

## Storage and namespace lifetime

Install the [administrator setup](README.md) on a dedicated test machine first.
It needs the ext4/XFS utilities and loop-mount support. From a complete
checkout, run as the ordinary test user:

```sh
run="$HOME/sandbox-validation/$(date -u +%Y%m%d-%H%M%S)"
mkdir -p "$run"
sudo python3 -I systemd-backend/test_storage_live.py \
  --uid "$(id -u)" --work-dir "$run/storage"
```

The controller formats only freshly created sparse image files, mounts them
alongside a private tmpfs fixture, and runs the launcher tests as the specified
ordinary user. On SELinux systems, fresh fixture roots receive their normal
home-path labels before user files are created. No additional policy is loaded.

The baseline uses the work directory's filesystem. For tmpfs, ext4 and XFS,
the default matrix tests the source and capture both on that filesystem,
only the source there, and only the capture there. The other side uses the
baseline filesystem. Nine checks run in each layout:

- transient identities, ownership and persistence across allocations;
- switching available backends without losing saves or overlay data;
- live edits through `sandbox-attach --put`;
- listing, reset-install and deletion;
- no supplementary groups, capabilities or setup descriptors in the game;
- repeated exits/stops, with namespace registry entries released;
- concurrent captures with separate overlays and saves, including stopping
  one while the other keeps running;
- public foreign-owned game data and refusal to delegate its closed directory;
- nsresourced's write restriction: a managed namespace cannot create a file
  in a world-writable folder it was not given (launches work without it).

Logs and `results.json` remain in the work directory. Unavailable services,
skipped checks and empty test runs are failures, even if unittest exits zero.
The controller unmounts
fixtures and removes their images even if tests fail. If unmounting fails,
cleanup stops and keeps the image: finish the test processes before retrying
the unmount. A narrower run is also available:

```sh
sudo python3 -I systemd-backend/test_storage_live.py \
  --uid "$(id -u)" --work-dir "$run/xfs" --filesystems xfs --layouts both
```

Public foreign-owned sources can be read and new files/saves captured without
changing their originals. Their existing permissions remain enforced. On the
tested kernel, replacing a lower inode whose owner is outside the managed
mapping also failed with `EOVERFLOW` ("Value too large for defined data type").
Use a copy owned by the launching user when the game needs to change those
existing files. Arbitrary foreign ownership and ACL support is not established.
The tested directory mapping produced a read-only overlay when the caller's
primary GID differed from their UID. Setup and launch now refuse that identity
layout explicitly; supporting it remains open.

## Graphics evidence

The [media probe](probes/media.py) creates a private headless compositor
and audio graph. Ordinary mode allows software rendering and reports it.
A DRM open or ioctl alone is not acceleration evidence. To require hardware:

```sh
dbus-run-session -- python3 -I systemd-backend/probes/media.py \
  --work-dir "$HOME/sandbox-m-hw" \
  --device-dir "/run/sandboxgame/render/$(id -u)" --require-hardware
```

Choose a fresh, short work path; Unix socket path limits apply. Hardware mode
uses a GL compositor by default. The client checks its actual EGL display/device,
rejects identified software rendering, and requires that device to report the
mapped `/dev/dri/renderD128`. Missing device-query/render-node information also
fails conservatively. A failed query alone does not prove a GPU cannot render.
`--weston-renderer pixman` or `--weston-renderer gl` selects the private compositor
explicitly; this does not bypass the hardware requirement.

Both modes check pixel readback and a compositor frame callback. The probe
currently binds `renderD128`; other GPU selections need separate coverage.
Passing EGL does not establish DMA-BUF transport, Vulkan, gamescope, Xwayland
or Proton behavior. On a virtual machine without a GPU, `--gamescope` aborts identically under
`SANDBOX_SEPARATE_UID=0` and `systemd`: gamescope selects llvmpipe and fails
`vkAllocateMemory` before showing anything. llvmpipe has no
`VK_EXT_physical_device_drm`, so the card/render node matching gamescope does
on real GPUs is not exercised there; see the desktop results below.

## On a desktop with a GPU

[`desktop-gpu-check.sh`](desktop-gpu-check.sh) runs the graphics checks on
an ordinary openSUSE Tumbleweed desktop, in its Wayland session, with no
games running:

```sh
systemd-backend/desktop-gpu-check.sh
```

It installs the administrator setup with sudo and removes it again at the
end (keeping one that was there before, or with `--keep-setup`). Then it
runs `vulkaninfo`, `eglinfo`, `vkcube` in a window and inside gamescope, and
`glxinfo` in gamescope's Xwayland, plus `vkcube` with its Wayland traffic
logged to count DMA-BUF buffers against shared-memory pools, as throwaway games under
`SANDBOX_SEPARATE_UID=0` and `systemd`, and the hardware-only media probe
when its build tools are there. Missing tools are skipped and named
(`vulkan-tools`, `Mesa-demo-egl`, `gamescope`). The user's per-user installation,
settings and games are not used. Logs and `summary.txt` stay in
`.gpu-check/DATE` in the checkout.

With `--game PATH` (repeatable; `--name NAME` after one whose sandbox was
renamed) it launches the user's own games instead, as "Sandbox game" does and with
their preferences, but under the systemd backend and in a capture of their
own, `NAME-systemd-test`; the game's own capture and folder stay as they
are. It records the render node the game got, which of its processes have
the GPU open, and whether the capture stays the user's on disk. The results call
the games `game1`, `game2` and so on: their folder and sandbox names, and the
names of the files at the top of their folders, are redacted from every
result file, also as process names and in any case.

Results on an RX 9070 XT desktop (Mesa 26.2.5, gamescope 3.16.31): under
the systemd backend the game had the helper's render node copy, and Vulkan,
`vkcube` in a window and in nested gamescope, and Xwayland's OpenGL all ran
on the GPU, the same as under the default backend.

## Boot ordering

On a desktop, [`desktop-boot-check.sh`](desktop-boot-check.sh) does all of
the below: `before` installs the setup and notes the boot, and `after`, run
in the new boot's session, checks each requirement with a PASS or FAIL line,
launches a throwaway game and offers to remove the setup. It reads unit
start order from the boot's journal, since systemd forgets the timestamps of
a socket-activated service once it has gone idle. One SELinux denial is
known and harmless: stock policy keeps `systemd-mountfsd` from searching
`/proc/pressure`, where systemd daemons watch for memory pressure, once per
start; the check counts it apart.

To check by hand, use a dedicated test machine, or one whose other users have
agreed to a reboot. Before rebooting:

```sh
cat /proc/sys/kernel/random/boot_id > "$run/boot-before"
systemctl is-enabled sandbox-game-render-devices.service \
  systemd-nsresourced.socket systemd-mountfsd.socket
sudo systemctl reboot
```

After the reboot, set `run` to the same directory again. Verify a new boot ID
and inspect activation from that boot, rather than manually starting a service
and treating it as boot coverage:

```sh
test "$(cat "$run/boot-before")" != "$(cat /proc/sys/kernel/random/boot_id)"
systemctl status sandbox-game-render-devices.service run-sandboxgame-render.mount \
  systemd-nsresourced.socket systemd-mountfsd.socket
systemctl show sandbox-game-render-devices.service run-sandboxgame-render.mount \
  systemd-user-sessions.service -p Id -p ActiveEnterTimestampMonotonic
systemctl show systemd-nsresourced.service -p Wants -p After
sudo journalctl -b -u sandbox-game-render-devices.service \
  -u run-sandboxgame-render.mount -u modprobe@overlay.service \
  -u systemd-nsresourced.service -u systemd-mountfsd.service
findmnt /run/sandboxgame/render
ls -l "/run/sandboxgame/render/$(id -u)"
```

The render service must start after its mount and before user sessions. The
store must be its dedicated device-enabled tmpfs, with aliases only for the
allowlisted users. Overlay loading must precede namespace-service startup.
On SELinux systems, check enforcing mode, loaded policy and new delegation
AVCs. Then repeat an ordinary unprivileged launch and the storage/media probes,
plus service/mount stop and regrant.

The first desktop reboot check found the delegation sockets, overlay loading,
SELinux policy and storage launch working, but the render service and mount
never started (13 checks passed, 7 failed). The enabled service pointed into
`/usr/local`, a separate subvolume unavailable when PID 1 loads the boot
transaction. Both unit definitions now install in `/etc/systemd/system`,
and the service explicitly waits for the helper's filesystem. Installer
updates migrate the previous unit files and enablement. A regression checks
systemd's actual boot transaction with `/usr/local` unavailable.

The repeat desktop reboot check passed all **20 checks** with the corrected
layout. The dedicated mount started at 17.685s, the render service at 19.522s,
and user sessions at 20.845s. The caller-owned 0600 render alias matched the
GPU's device number; overlay loading preceded nsresourced; the storage launch
wrote and saved successfully with caller-owned captures. SELinux was enforcing
with the service policy loaded and only the known pressure denial. Removal
then revoked aliases and removed the setup cleanly. `boot-ordering.txt`
collects PID 1's relevant diagnostics alongside the unit journal.

## Results and open checks

Btrfs, tmpfs, ext4 and XFS passed the same-filesystem matrix with SELinux
enforcing. Separate source/capture layouts were also exercised. Testing found
truncated namespace names colliding between concurrent launches; the shorter
name now preserves the complete PID even after UID prefixing. A buffered
readiness read in the test helper also dropped subsequent output; it now
leaves the pipe unbuffered until readiness is consumed.

On systemd 262.2 (openSUSE Tumbleweed, kernel 7.3.8, SELinux enforcing),
updating an existing 261.4 setup with the administrator installer passed its
package consistency check. The storage probe and the live backend suite
passed (33 tests, one skipped for its root-created fixture), with no
delegation denials. 262 marks nsresourced's userdb socket with the IDs and
names it serves, but userdb applies that filter only to user and group
records, not to memberships. One launch test still sent nsresourced 87
membership lookups without the polkit drop-in, against 6 with it, so the
drop-in stays.

The installer used to add a drop-in ordering nsresourced after overlayfs; the
vendor unit has `Wants=` and `After=modprobe@overlay.service` itself. On the
same versions, a boot without the drop-in still loaded overlayfs first, and
the live backend suite passed (33 tests, the same one skipped). With
`modprobe@overlay.service` masked for a boot, as a control, the overlay mount
failed with `EPERM`: the order matters, and the vendor unit provides it.

EGL rendered the expected pixel and received a frame callback with llvmpipe.
The device report identified software rendering and no render node; hardware
mode correctly rejected it, including with a GL compositor. This is software
path validation, not an accelerated result.

The complete private media probe passed playback and recording/module denial.
Earlier attempts intermittently failed Pulse connection setup with "Protocol
error"; these remain failures, not evidence of recording denial. The same
failure occurs with no sandbox: about 1 in 75 short `pactl` clients of the
restricted server (`audio/sandbox-pulse.conf`) on the probe's private graph,
and none of the unrestricted server's. pipewire-pulse 1.6.9 (and master)
replies to SET_CLIENT_NAME after its first sync even when WirePlumber has
not yet let the client see its own client object; the reply then carries
index 4294967295 and libpulse rejects it. This affects the restricted sound
server under every backend. Fixing it would mean patching PipeWire, which
this project does not carry; it is a known limitation.

Render-service boot activation and ordering passed the desktop reboot check.
Frames reached the compositor and gamescope as DMA-BUF under both backends. On the
desktop (see above), Vulkan, OpenGL, EGL, gamescope/Xwayland and real games --
Proton, NW.js, Ren'Py, mkxp-z, Pixel Game Maker MV -- ran on the GPU.

One full-suite run made alongside the loop-mount matrix also saw a single
ordinary-backend overlay mount fail with `EPERM`. Twelve focused repetitions
passed, as did the later full suite and two more run during a complete
storage matrix; its cause remains unconfirmed. Keep this
stress result in scope before declaring general-use readiness.
