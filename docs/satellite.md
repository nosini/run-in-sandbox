# Private satellite build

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

To move to a new fork commit, push it with a new `sandbox-*` tag, wait for
its release, and update `COMMIT`, `TAG` and `SHA256` in `scripts/get-satellite.sh`
from the release's `SHA256SUMS`.

Both the installed launcher and direct checkout runs find the binary under
`~/.local/lib/sandbox-game/` automatically, and rerunning `./install.sh` keeps
it in place. To return to the system satellite, remove
`~/.local/lib/sandbox-game/sandbox-xwayland-satellite` and
`~/.local/lib/sandbox-game/satellite-LICENSE`. Uninstalling sandbox-game
removes both files.

The launcher mounts the helper read-only inside the sandbox and protects its
internal Wayland socket with the same Landlock rules as the system backend.
