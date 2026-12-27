#!/usr/bin/env -S python3 -I
"""Compare native and rootless gVisor Venus clients on one private vtest server.

Run from the checkout on x86-64 openSUSE with runsc (including gvisor-bin),
bubblewrap, gcc, vulkan-headers, vulkan-devel, libvulkan_virtio and
virglrenderer-test-server.
--lavapipe needs libvulkan_lvp and access to /dev/udmabuf. --display also needs
Xvfb, vkcube and libvulkan_lvp. Window tests need Xwayland and, for the cube,
vkcube. --gamescope also needs gamescope. --audio needs the project's
playback-only sandbox-pulse server. --dxvk uses the openSUSE wine and dxvk
packages. --proton DIR uses DWProton with its own DXVK. Both need
mingw64-cross-gcc for the built-in D3D11 test.
Use only trusted programs here.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import json
import mmap
import os
from pathlib import Path
import re
import resource
import runpy
import secrets
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
SECURITY = HERE.parent / "src/security"
ICDS = Path("/usr/share/vulkan/icd.d")
VENUS = ICDS / "virtio_icd.x86_64.json"
LVP = ICDS / "lvp_icd.x86_64.json"
DXVK = Path("/usr/libexec/dxvk/lib64")
MINGW = "x86_64-w64-mingw32-gcc"


@contextlib.contextmanager
def service(command, **kwargs):
    proc = subprocess.Popen(command, start_new_session=True, **kwargs)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


@contextlib.contextmanager
def display(tmp):
    # FamilyWild and an empty display number match a private X server even
    # when gVisor supplies a different hostname. Keep the cookie off argv.
    auth = tmp / "Xauthority"
    auth.write_bytes(struct.pack(">HHHH18sH16s", 65535, 0, 0, 18, b"MIT-MAGIC-COOKIE-1",
                                 16, secrets.token_bytes(16)))
    x11, screen = tmp / "xvfb", tmp / "screen"
    for path in (x11, screen):
        path.mkdir(mode=0o700, exist_ok=True)
    command = confined(tmp, base_sandbox() + [
        "--bind", x11, "/tmp/.X11-unix", "--bind", screen, "/screen",
        "--ro-bind", auth, "/auth", "--symlink", "usr/bin", "/bin"], [
        "Xvfb", "-fbdir", "/screen", "-displayfd", "1", "-screen", "0", "640x480x24",
        "-nolisten", "tcp", "-auth", "/auth"])
    with (tmp / "xvfb.log").open("w") as log, service(
            command, stdout=subprocess.PIPE, stderr=log) as xvfb:
        if not select.select([xvfb.stdout], [], [], 10)[0]:
            raise RuntimeError("Xvfb did not start")
        number = xvfb.stdout.readline().strip()
        if not number.isdigit():
            raise RuntimeError("Xvfb did not return a display number")
        number = int(number)
        name = f":{number}"
        mounts = {f"/tmp/.X11-unix/X{number}": x11 / f"X{number}", "/auth": auth}
        yield mounts, dict(DISPLAY=name, XAUTHORITY="/auth", MESA_VK_WSI_DEBUG="sw")


def filtered(tmp, args, mode=None):
    """Run a bwrap command under one of the launcher's syscall filters."""
    program = tmp / f"seccomp{mode or ''}.bpf"
    if not program.exists():
        with program.open("wb") as out:
            subprocess.run([sys.executable, "-I", SECURITY / "sandbox-seccomp", *([mode] if mode else [])],
                           env={"PATH": "/usr/bin:/bin"}, stdout=out, check=True)
    return ["/bin/sh", "-c", 'exec "$@" 9<"$0"', program, args[0], "--seccomp", "9", *args[1:]]


def confined(tmp, args, command, mode=None):
    """Run a helper under a syscall filter, with Landlock for its mounts."""
    rules, i = ["--ls", "/"], 1
    while i < len(args):
        name = args[i]
        if name in ("--bind", "--dev-bind", "--ro-bind", "--ro-bind-try"):
            rules += ["--ro" if name.startswith("--ro") else "--rw", args[i + 2]]
        elif name in ("--dev", "--tmpfs", "--dir"):
            rules += ["--rw", args[i + 1]]
        elif name == "--proc":
            rules += ["--ro", args[i + 1]]
        i += {"--bind": 3, "--dev-bind": 3, "--ro-bind": 3, "--ro-bind-try": 3, "--symlink": 3,
              "--setenv": 3, "--dev": 2, "--tmpfs": 2, "--dir": 2, "--proc": 2, "--perms": 2}.get(name, 1)
    landlock = "/run/sandbox-landlock"
    return filtered(tmp, [*args, "--ro-bind", SECURITY / "sandbox-landlock", landlock, "--",
                          "/usr/bin/python3", "-I", landlock, "--ro", landlock, *rules,
                          "--require", "fs,scope", "--", *command], mode)


def base_sandbox():
    return ["bwrap", "--unshare-all", "--unshare-user", "--disable-userns", "--new-session",
            "--die-with-parent", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--clearenv", "--setenv", "PATH", "/usr/bin",
            "--setenv", "HOME", "/tmp", "--setenv", "XDG_RUNTIME_DIR", "/tmp"]


def gpu_sandbox(software):
    args = base_sandbox()
    if software:
        args += ["--setenv", "VK_DRIVER_FILES", LVP]
        args += ["--dev-bind", "/dev/udmabuf", "/dev/udmabuf"]
    else:
        nodes = list(Path("/dev/dri").glob("renderD*"))
        if not nodes:
            raise RuntimeError("No render node. Use --lavapipe for a software server.")
        for path in ("/sys/bus", "/sys/class/drm", "/sys/dev/char", "/sys/devices"):
            args += ["--ro-bind-try", path, path]
        args += ["--setenv", "VK_LOADER_DRIVERS_DISABLE", "*lvp*"]
        for node in nodes:
            args += ["--dev-bind", node, node]
    return args


def renderer(tmp, software):
    args = gpu_sandbox(software) + ["--bind", tmp / "socket", "/socket"]
    return confined(tmp, args, [shutil.which("virgl_test_server"), "--venus", "--no-virgl",
                                "--socket-path", "/socket/venus"], "--venus")


@contextlib.contextmanager
def desktop(tmp):
    """Yield a Wayland socket restricted by security-context-v1."""
    parent = Path(os.environ["XDG_RUNTIME_DIR"]) / os.environ["WAYLAND_DISPLAY"]
    if not parent.is_socket():
        raise RuntimeError(f"No desktop Wayland socket at {parent}")
    # The launcher holds the client for this protocol as two pieces of Python.
    text = (HERE.parent / "src/sandbox-game").read_text()
    code = "\n".join(re.search(rf"^read -r -d '' {name} <<'EOF' \|\| true\n(.*?)^EOF$", text, re.M | re.S)[1]
                     for name in ("WAYLAND_CLIENT", "SECURITY_CONTEXT"))
    with subprocess.Popen([sys.executable, "-I", "-c", code, parent, tmp, "sandbox-game-gvisor",
                           f"gvisor.{os.getpid()}"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True) as helper:
        line = helper.stdout.readline().strip()
        if line.startswith("ready /"):
            yield Path(line.removeprefix("ready "))
            helper.stdin.close()
            return
    if helper.returncode != 3:
        raise RuntimeError(f"Could not restrict the Wayland connection: {line}")
    print("WARNING: this compositor has no security-context-v1. The window's X server "
          "gets the unrestricted desktop socket.", file=sys.stderr, flush=True)
    yield parent


@contextlib.contextmanager
def audio_relay(tmp, pulse):
    """Keep the sound server's own socket out of gVisor."""
    folder = tmp / "audio"
    folder.mkdir(mode=0o700)
    command = confined(tmp, base_sandbox() + [
        "--ro-bind", pulse, "/sandbox-pulse", "--bind", folder, "/audio",
        "--ro-bind", HERE / "gvisor/pulse.py", "/pulse.py"], [
        "/usr/bin/python3", "-I", "-S", "/pulse.py", "--serve", "/sandbox-pulse", "/audio/native"])
    with (tmp / "audio.log").open("w") as log, service(
            command, stdin=subprocess.DEVNULL, stdout=log, stderr=log) as relay:
        for _ in range(100):
            if (folder / "native").is_socket():
                break
            if relay.poll() is not None:
                raise RuntimeError("The sound relay exited")
            time.sleep(.05)
        else:
            raise RuntimeError("Timed out waiting for the sound relay")
        yield folder / "native"


def display_sandbox(tmp, cmd, wayland):
    # Private mount and network namespaces separate both filesystem
    # and abstract X11 sockets from the desktop, even for the same :N.
    x11 = tmp / "x11"
    x11.mkdir(mode=0o700)
    cmd += ["--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
            "--bind", x11, "/tmp/.X11-unix",
            "--perms", "0700", "--dir", "/run/gs", "--setenv", "XDG_RUNTIME_DIR", "/run/gs"]
    for name in ("ld.so.cache", "alternatives", "fonts", "vulkan", "glvnd", "egl", "drirc", "localtime"):
        cmd += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    # X servers let in the user they run as, and look up its name for that.
    passwd = tmp / "passwd"
    passwd.write_text(f"player:x:{os.getuid()}:{os.getgid()}::/tmp:/bin/sh\n")
    cmd += ["--ro-bind", passwd, "/etc/passwd"]
    if wayland:
        cmd += ["--ro-bind", wayland, "/run/gs/parent", "--setenv", "WAYLAND_DISPLAY", "parent"]
    return x11


@contextlib.contextmanager
def xwayland(tmp, geometry="800x600"):
    # A single root window presented with wl_shm. Only the vtest server
    # needs a GPU in this mode.
    cmd = base_sandbox()
    server_command = ["Xwayland", "-shm", "-geometry", geometry, "-noreset",
                      "-nolisten", "tcp", "-displayfd", "1"]
    with desktop(tmp) as wayland, (tmp / "xwayland.log").open("w") as log, contextlib.ExitStack() as stack:
        x11 = display_sandbox(tmp, cmd, wayland)
        server = stack.enter_context(service(
            confined(tmp, cmd, server_command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=log))
        if not select.select([server.stdout], [], [], 15)[0]:
            raise RuntimeError("Timed out waiting for Xwayland")
        number = server.stdout.readline().strip()
        if not number.isdigit():
            raise RuntimeError("Xwayland did not return a display number")
        sock = x11 / f"X{int(number)}"
        if sock.is_symlink() or not sock.is_socket():
            raise RuntimeError("Missing private Xwayland socket")
        yield {f"/tmp/.X11-unix/{sock.name}": sock}, f":{int(number)}"


@contextlib.contextmanager
def gamescope(tmp, backend, software):
    with desktop(tmp) if backend == "wayland" else contextlib.nullcontext() as wayland:
        yield from gamescope_window(tmp, backend, software, wayland)


def gamescope_window(tmp, backend, software, wayland):
    cmd = gpu_sandbox(software)
    x11 = display_sandbox(tmp, cmd, wayland)
    cmd += ["--ro-bind", shutil.which("Xwayland"), "/run/xwayland-real",
            "--ro-bind", HERE / "xwayland-no-glamor", "/usr/bin/Xwayland"]
    if not software:
        # Gamescope needs primary node metadata for Vulkan device discovery
        # even without a desktop. Bubblewrap's ordinary bind sets nodev.
        for node in Path("/dev/dri").glob("card*"):
            if node.is_char_device():
                cmd += ["--ro-bind", node, node]

    # Let gamescope announce its own DISPLAY after Xwayland is ready.
    # Connecting a readiness probe and closing it can terminate Xwayland.
    cmd = confined(tmp, cmd, [
        "gamescope", "--backend", backend, "-W", "800", "-H", "600",
        "-w", "800", "-h", "600", "-r", "60", "--", "sh", "-c",
        'touch "/tmp/.X11-unix/ready$DISPLAY"; exec sleep infinity'])
    with (tmp / "gamescope.log").open("w") as log, service(
            cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log) as gs:
        for _ in range(300):
            if gs.poll() is not None:
                raise RuntimeError(f"gamescope exited during startup ({gs.returncode})")
            for marker in x11.glob("ready:*"):
                number = marker.name.removeprefix("ready:")
                sock = x11 / ("X" + number)
                if number.isdecimal() and not sock.is_symlink() and sock.is_socket():
                    yield {f"/tmp/.X11-unix/{sock.name}": sock}, f":{number}"
                    return
            time.sleep(.05)
        raise RuntimeError("Timed out waiting for gamescope's Xwayland socket")


def report_failure(logs, debug):
    # StartRoot can report only EOF if the Sentry exits during startup.
    # The first lines of a Go panic identify the failure before the stacks
    # of unrelated goroutines. Keep the end of the other logs for context.
    for log in sorted(logs.glob("*.txt")):
        # gVisor can write here. Don't follow a link it made.
        if log.is_symlink() or not log.is_file():
            continue
        lines = log.read_text(errors="replace").splitlines()
        if log.name == "panic.txt":
            excerpt = lines[:36]
        else:
            count = 16 if log.name.endswith(".boot.txt") else 5
            split = max(0, len(lines) - count) if debug else len(lines)
            markers = ("cannot import host fd", "Error creating file from host FD",
                       "FATAL ERROR", "panic:", "fatal error:")
            errors = [line for line in lines[:split] if any(msg in line for msg in markers)]
            excerpt = errors[:8] + lines[split:]
        if excerpt:
            print(f"--- {log.name} ---", file=sys.stderr)
            for line in excerpt:
                print(line[:500], file=sys.stderr)


def limit():
    """Continue in a systemd scope with the launcher's memory and task limits."""
    group = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().rpartition("::")[2].strip())
    if os.environ.pop("GVISOR_CHECK_SCOPE", None) is None:
        command = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
                   "-p", "MemoryHigh=72%", "-p", "MemoryMax=80%", "-p", "MemorySwapMax=4G",
                   "-p", "TasksMax=4096", "--"]
        if shutil.which("systemd-run") and not subprocess.run([*command, "true"],
                                                              stderr=subprocess.DEVNULL).returncode:
            os.environ["GVISOR_CHECK_SCOPE"] = "1"
            os.execvp(command[0], [*command, sys.executable, "-I", *sys.argv])
    missing = []
    for name in ("memory", "pids"):
        try:
            limited = (group / f"{name}.max").read_text().strip() != "max"
        except OSError:
            limited = False
        if not limited:
            missing.append({"memory": "memory", "pids": "task"}[name])
    if missing:
        print(f"WARNING: running without a {' or '.join(missing)} limit. The systemd user manager "
              "is missing or was not given that controller.", file=sys.stderr, flush=True)


def refuse_sockets(folder):
    """gVisor lets the game connect to any host socket under its mounts."""
    for path, _, files in os.walk(folder):
        for name in files:
            if stat.S_ISSOCK(os.lstat(os.path.join(path, name)).st_mode):
                raise SystemExit(f"Refusing {folder}: it contains the socket {os.path.join(path, name)}")


def confine():
    """Keep crashes out of the core dump service and clean up on SIGTERM."""
    # A pipe handler such as systemd-coredump ignores 0.
    resource.setrlimit(resource.RLIMIT_CORE, (1, 1))
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))


def run_client(command, tmp, timeout, env=None):
    # A terminal opened with TIOCGPTPEER can return O_CLOEXEC in
    # F_GETFL. The Sentry copies it into F_SETFL to enable nonblocking
    # I/O and its seccomp filter kills it. These tests need no terminal.
    # Stream game output as it arrives, including on long runs.
    with subprocess.Popen(command, cwd=tmp, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as proc:
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = max(0, deadline - time.monotonic())
                if not remaining or not select.select([proc.stdout], [], [], remaining)[0]:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                data = proc.stdout.read1(65536)
                if not data:
                    break
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            return proc.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            if proc.poll() is None:
                proc.kill()


def sandbox(tmp, label, command, env, mounts, dmabuf=False, debug=False, timeout=30, game_dir=None):
    # runsc bwrap in release-20261226.0 loses --host-uds=open when it
    # re-execs runsc. Use the rootless OCI path with an empty root instead.
    paths = {"/usr/lib64": "/usr/lib64", "/lib64": "/lib64",
             "/usr/share/vulkan/icd.d": ICDS, **mounts}
    if game_dir is None:
        executable = Path(command[0])
        paths[command[0]] = tmp / executable.name if executable.parent == Path("/test") else executable
    else:
        # The supplied command is a guest path. Never resolve it as a
        # host mount, even if a file with that name exists on the host.
        paths["/game"] = game_dir
        for path in ("/usr/bin", "/bin", "/usr/share/X11", "/usr/share/fonts", "/etc/fonts"):
            if Path(path).is_dir():
                paths[path] = path
    spec = {
        "ociVersion": "1.0.2",
        "root": {"path": "rootfs", "readonly": True},
        "process": {"args": command, "env": [f"{k}={v}" for k, v in env.items()],
                    "cwd": "/game" if game_dir else "/",
                    "noNewPrivileges": True, "user": {"uid": 0, "gid": 0}},
        "mounts": [{"destination": dst, "type": "bind", "source": str(Path(src).resolve()),
                    "options": ["bind", "ro", "nosuid", "nodev"]} for dst, src in paths.items()],
        "linux": {"namespaces": [{"type": kind} for kind in ("mount", "pid", "ipc", "uts", "network")]},
    }
    # The X11 mount under /tmp stops runsc from providing its usual
    # writable /tmp on a read-only root. Mount it before the socket.
    if game_dir is not None:
        spec["mounts"].insert(0, {"destination": "/tmp", "type": "tmpfs", "source": "tmpfs",
                                  "options": ["mode=1777", "size=4g", "nosuid", "nodev"]})
    # The runtime gets a sandbox of its own, with nothing but these mounts, so
    # breaking out of gVisor doesn't reach the user's files or the desktop.
    # It needs user namespaces and mounts, which rules out Landlock here.
    runtime = Path(shutil.which("runsc")).resolve()
    outer = ["bwrap", "--unshare-all", "--unshare-user", "--die-with-parent", "--new-session", "--clearenv",
             "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/state"]
    if runtime.is_relative_to("/usr"):
        outer += ["--ro-bind", "/usr", "/usr", "--symlink", "usr/lib64", "/lib64"]
        program = str(runtime)
    else:
        outer += ["--ro-bind", runtime.parent, "/runtime"]
        program = "/runtime/runsc"
    for number, mount in enumerate(m for m in spec["mounts"] if m["type"] == "bind"):
        outer += ["--ro-bind", mount["source"], f"/mounts/{number}"]
        mount["source"] = f"/mounts/{number}"
    config = tmp / "config.json"
    config.write_text(json.dumps(spec))
    logs = tmp / label
    logs.mkdir()
    outer += ["--ro-bind", config, "/bundle/config.json", "--tmpfs", "/bundle/rootfs", "--bind", logs, "/logs",
              "--remount-ro", "/", "--chdir", "/bundle", "--"]
    runsc = [program, "--root=/state", "--rootless", "--ignore-cgroups", "--platform=systrap",
             "--network=none", "--host-uds=open", "--debug-log=/logs/", "--panic-log=/logs/panic.txt"]
    if dmabuf:
        runsc.append("--venus-dmabuf")
    if debug:
        runsc.append("--debug")
    code = None
    try:
        # Everything in there ends with bwrap, so no runsc delete is needed.
        code = run_client(filtered(tmp, [*outer, *runsc, "run", label], "--gvisor"), tmp, timeout,
                          {"PATH": "/usr/bin:/bin"})
        return code
    finally:
        if code != 0:
            report_failure(logs, debug)


def check_imports(tmp, debug):
    # A pidfd from a dead process has no file type on pidfs, like a DMA-BUF.
    # It must still be refused. Send it first so a failed import cannot
    # masquerade as success by just dropping the connection.
    fixture = tmp / "fixture"
    fixture.mkdir()
    with contextlib.ExitStack() as stack:
        def owned(fd):
            stack.callback(os.close, fd)
            return fd

        with subprocess.Popen(["/usr/bin/true"]) as child:
            pidfd = owned(os.pidfd_open(child.pid))
        mem = owned(os.memfd_create("pixels", os.MFD_ALLOW_SEALING))
        length = 256 * mmap.PAGESIZE  # as in check-import.c
        os.ftruncate(mem, length)
        fcntl.fcntl(mem, fcntl.F_ADD_SEALS, fcntl.F_SEAL_SHRINK)
        os.pwrite(mem, bytes([42]), 0)
        device = owned(os.open("/dev/udmabuf", os.O_RDWR))
        # linux/udmabuf.h UDMABUF_CREATE on x86-64.
        request = bytearray(struct.pack("IIQQ", mem, 1, 0, length))
        dma = owned(fcntl.ioctl(device, 0x40187542, request))
        server = stack.enter_context(socket.socket(socket.AF_UNIX))
        server.bind(str(fixture / "import"))
        server.listen()
        server.settimeout(5)

        disk = owned(os.open(__file__, os.O_RDONLY))
        timer = owned(os.timerfd_create(time.CLOCK_MONOTONIC, flags=os.TFD_CLOEXEC))
        shm = owned(os.memfd_create("shm", os.MFD_ALLOW_SEALING))
        os.write(shm, bytes([42]))

        def serve(extra):
            conn, _ = server.accept()
            with conn:
                socket.send_fds(conn, [b"p"], [pidfd])
                if extra:
                    for tag, fd in ((b"c", device), (b"s", server.fileno()), (b"f", disk),
                                    (b"t", timer), (b"m", shm)):
                        socket.send_fds(conn, [tag], [fd])
                socket.send_fds(conn, [b"d"], [dma])
                conn.settimeout(10)
                data = bytearray()
                # Pause before each send so the client fills the socket buffer.
                for end in (length, None):
                    time.sleep(.2)
                    while end is None or len(data) < end:
                        part = conn.recv(65536 if end is None else min(65536, end - len(data)))
                        if not part:
                            return data
                        data += part

        with ThreadPoolExecutor(1) as pool:
            for enabled in (False, True):
                mode = "enabled" if enabled else "disabled"
                task = pool.submit(serve, enabled)
                code = sandbox(tmp, "import-" + mode, ["/test/import", mode], {},
                               {"/fixture": fixture}, dmabuf=enabled, debug=debug)
                if code:
                    raise RuntimeError(f"Import test failed with flag {mode} ({code})")
                sent = task.result()
                shared = os.pread(mem, length, 0)
                if shared[-1] != (77 if enabled else 0):
                    raise RuntimeError(f"Incorrect shared memory contents with flag {mode}")
                if sent != (shared + b"head" + shared if enabled else b""):
                    raise RuntimeError(f"Incorrect socket data with flag {mode}")
                print(f"import-{mode}: PASS", flush=True)


def watch_pixels(path, done):
    # Xvfb -fbdir stores an XWD header, colour table and the screen pixels.
    # Sample the centre of the cube. Ignore blank and flat-colour frames.
    samples = set()
    while not done.wait(.01):
        try:
            frame = path.read_bytes()
        except FileNotFoundError:
            continue
        if len(frame) < 100:
            continue
        header = struct.unpack_from(">25I", frame)
        stride = header[12]
        start = header[0] + 12 * header[19] + 180 * stride
        if header[11] != 32 or stride < 1280 or len(frame) < start + 80 * stride:
            continue
        region = frame[start:start + 80 * stride]
        sample = b"".join(region[i + 720:i + 1280:4] for i in range(0, len(region), stride * 4))
        if len(set(sample)) >= 4:
            samples.add(sample)
            if len(samples) >= 3:
                return True
    return False


def sample_game(path, done, rootful, d3d11=False):
    # Connect only to the private Xwayland socket. Keep the connection
    # open during startup because gamescope's Xwayland terminates with its last client.
    x11 = runpy.run_path(str(HERE / "dri3_open_probe.py"))
    reply = x11["reply"]
    samples = changes = blanks = jumps = switches = 0
    previous = level = window = None
    positions = set()
    try:
        sock, _, root, _ = x11["connect"](str(path), timeout=2)
        with sock:
            while not done.wait(.005):
                focus = root
                if not rootful:
                    sock.sendall(struct.pack("<BxH", 43, 1))  # GetInputFocus
                    focus, = struct.unpack_from("<I", reply(sock, []), 8)
                    if focus < 2:
                        continue
                # GetImage on a strip through the middle of an 800x600 game.
                sock.sendall(struct.pack("<BBHIhhHHI", 73, 2, 5, focus, 240, 296, 320, 8, 0xFFFFFFFF))
                try:
                    image = reply(sock, [])
                except x11["XError"] as exc:
                    if exc.code not in (8, 9):  # unmapped or destroyed
                        raise
                    continue
                if image[1] not in (24, 32) or len(image) != 32 + 320 * 8 * 4:
                    raise RuntimeError("Unexpected X11 pixel format")
                if window != focus:
                    switches += int(window is not None)
                    window = focus
                    previous = level = None
                # Ignore padding/alpha and identical samples. Don't count
                # the blank window while the game is still loading.
                rgb = image[32::4] + image[33::4] + image[34::4]
                samples += 1
                if d3d11:
                    # Wine startup can change the screen. Look for the disk
                    # from d3d11.c at different positions on the middle row.
                    start = 32 + 4 * 320 * 4
                    row = image[start:start + 320 * 4]
                    left = row.find(bytes((191, 223, 32)))  # BGR, UNORM8
                    if left >= 0 and left % 4 == 0:
                        positions.add(left // 4)
                if rgb == previous:
                    continue
                flat = max(rgb) - min(rgb) < 8
                if previous is None and flat:
                    continue
                mean = sum(rgb) / len(rgb)
                jumps += int(level is not None and abs(mean - level) >= 64)
                blanks += int(flat)
                changes += int(previous is not None)
                previous, level = rgb, mean
    except (EOFError, ConnectionError):
        pass  # Xwayland may close as the game exits.
    except OSError as exc:
        raise RuntimeError(f"X11 sampling failed: {exc}") from exc
    print(f"X11 samples={samples} changes={changes} flat={blanks} "
          f"brightness-jumps={jumps} window-switches={switches}", flush=True)
    if d3d11:
        print(f"D3D11 disk positions seen on X11: {len(positions)}", flush=True)
        return len(positions) >= 10
    return changes >= 3


@contextlib.contextmanager
def venus_server(tmp, software):
    venus_socket = tmp / "socket" / "venus"
    with (tmp / "server.log").open("w") as log, service(renderer(tmp, software),
                                                        stdout=log, stderr=log) as server:
        for _ in range(100):
            if venus_socket.is_socket():
                break
            if server.poll() is not None:
                raise RuntimeError("vtest server exited")
            time.sleep(.05)
        else:
            raise RuntimeError("Timed out waiting for vtest socket")
        yield


def checks(tmp, args):
    failures = []
    if args.dmabuf and args.lavapipe:
        check_imports(tmp, args.debug)
    common = dict(HOME="/tmp", XDG_RUNTIME_DIR="/tmp", PATH="/usr/bin",
                  MESA_SHADER_CACHE_DISABLE="true", VK_DRIVER_FILES=str(VENUS), VN_DEBUG="vtest")
    venus_socket = tmp / "socket" / "venus"
    guest = dict(common, VTEST_SOCKET_NAME="/socket/venus")

    def check(label, command, *, native=False, env=guest, mounts=None, dmabuf=args.dmabuf,
              timeout=30, game_dir=None):
        print(f"\n== {label}", flush=True)
        try:
            if native:
                code = subprocess.run(command, env=dict(env, VTEST_SOCKET_NAME=str(venus_socket)),
                                      timeout=timeout).returncode
            else:
                code = sandbox(tmp, label, command, env, mounts or {"/socket": venus_socket.parent},
                               dmabuf=dmabuf, debug=args.debug, timeout=timeout, game_dir=game_dir)
        except subprocess.TimeoutExpired:
            code = "timeout"
        success = "exited with status 0" if game_dir else "PASS"
        print(f"{label}: " + (f"FAIL ({code})" if code else success), flush=True)
        if code:
            failures.append(label)
        return not code

    with venus_server(tmp, args.lavapipe):
        if not check("native-fence", [tmp / "fence"], native=True) or not check(
                "native-readback", [tmp / "readback"], native=True):
            raise RuntimeError("Native Venus failed. Cannot evaluate gVisor.")
        check("gvisor-fence", ["/test/fence"])
        mapped = check("gvisor-readback", ["/test/readback"])
        if args.display:
            for software in (True, False):
                if not software and not mapped:
                    print("Skipping Venus cube because readback failed", flush=True)
                    continue
                label = "gvisor-software-cube" if software else "gvisor-venus-cube"
                with display(tmp) as (mounts, xenv), ThreadPoolExecutor(1) as pool:
                    cube = ["/usr/bin/vkcube", "--wsi", "xcb", "--c", "60"]
                    if software:
                        env = dict(xenv, VK_DRIVER_FILES=str(LVP), HOME="/tmp", XDG_RUNTIME_DIR="/tmp",
                                   MESA_SHADER_CACHE_DISABLE="true")
                    else:
                        mounts["/socket"] = venus_socket.parent
                        env = dict(guest, **xenv)
                    done = threading.Event()
                    samples = pool.submit(watch_pixels, tmp / "screen" / "Xvfb_screen0", done)
                    try:
                        passed = check(label, cube, mounts=mounts, env=env,
                                       dmabuf=args.dmabuf and not software)
                    finally:
                        done.set()
                    if passed and not samples.result():
                        print(f"{label}: no changing pixels detected", flush=True)
                        failures.append(label + "-pixels")
                    elif passed:
                        print(f"{label}: verified changing pixels", flush=True)
        if (args.gamescope or args.xwayland) and not failures:
            mode = "xwayland" if args.xwayland else "gamescope"
            window = xwayland(tmp, args.size) if args.xwayland else gamescope(tmp, args.gamescope, args.lavapipe)
            with contextlib.ExitStack() as stack:
                mounts, name = stack.enter_context(window)
                mounts["/socket"] = venus_socket.parent
                env = dict(guest, DISPLAY=name, MESA_VK_WSI_DEBUG="sw")
                if args.game:
                    folder, *command = args.game
                    env.update(PATH="/usr/bin:/bin", LANG="C.UTF-8", USER="player",
                               SDL_VIDEODRIVER="x11")
                    if args.dxvk or args.proton:
                        if args.proton:
                            mounts["/proton"] = args.proton
                            machine_id = tmp / "machine-id"
                            machine_id.write_text(os.urandom(16).hex() + "\n")
                            mounts["/etc/machine-id"] = machine_id
                            env.update(STEAM_COMPAT_DATA_PATH="/tmp/compat",
                                       STEAM_COMPAT_CLIENT_INSTALL_PATH="/tmp/steamclient",
                                       STEAM_COMPAT_INSTALL_PATH="/game", UMU_ID="umu-default",
                                       PROTON_NO_FSYNC="1", PROTON_USE_XALIA="0", DXVK_LOG_LEVEL="info")
                        else:
                            env["WINEPREFIX"] = "/tmp/pfx"
                            mounts["/usr/share/wine"] = "/usr/share/wine"
                            mounts["/dxvk"] = DXVK
                        mounts["/dxvk.sh"] = HERE / "gvisor/dxvk.sh"
                        for path in ("/usr/share/xkeyboard-config-2", "/usr/share/glvnd"):
                            if Path(path).is_dir():
                                mounts[path] = path
                        env.update(WINEARCH="win64", WINE_GRAPHICS_DRIVER="x11",
                                   WINEDLLOVERRIDES="mscoree,mshtml=", WINEDEBUG="fixme-all" if args.debug else "-all",
                                   DXVK_LOG_PATH="none", DXVK_FILTER_DEVICE_NAME="Virtio-GPU Venus")
                        command = ["/bin/sh", "/dxvk.sh", *command]
                    if args.pulse_socket:
                        # Keep Pulse on the byte stream across the Sentry boundary.
                        config = tmp / "client.conf"
                        config.write_text("enable-shm = no\nautospawn = no\n")
                        mounts["/etc/pulse/client.conf"] = config
                        mounts["/sandbox-pulse"] = stack.enter_context(audio_relay(tmp, args.pulse_socket))
                        mounts["/pulse.py"] = HERE / "gvisor/pulse.py"
                        command = ["/usr/bin/python3", "-I", "-S", "/pulse.py", *command]
                        env.update(PULSE_SERVER="unix:/tmp/pulse/native",
                                   PULSE_CLIENTCONFIG="/etc/pulse/client.conf",
                                   SDL_AUDIODRIVER="pulseaudio", ALSOFT_DRIVERS="pulse")
                    else:
                        env.update(SDL_AUDIODRIVER="dummy", ALSOFT_DRIVERS="null")
                    if args.d3d11:
                        print("Wine and DXVK test. The moving disk closes automatically.", flush=True)
                    else:
                        print("Trusted game test. /game is read-only. Quit within 5 minutes. "
                              "Settings and saves are discarded.", flush=True)
                    with ThreadPoolExecutor(1) as pool:
                        done = threading.Event()
                        if args.check_frames:
                            path = mounts[f"/tmp/.X11-unix/X{name[1:]}"]
                            samples = pool.submit(sample_game, path, done, args.xwayland, args.d3d11)
                        try:
                            label = f"gvisor-{mode}-" + ("d3d11" if args.d3d11 else "game")
                            passed = check(label, command, mounts=mounts, env=env,
                                           timeout=90 if args.d3d11 else 300, game_dir=folder)
                        finally:
                            done.set()
                        if args.check_frames and passed and not samples.result():
                            if args.d3d11:
                                raise RuntimeError("D3D11 disk not seen at 10 distinct positions on X11")
                            raise RuntimeError("Too few changing X11 samples")
                    if args.d3d11 and passed:
                        print(f"{label}: PASS (moving disk verified on X11)")
                    elif passed:
                        print("Check the game's renderer for Virtio-GPU Venus.")
                else:
                    width, height = args.size.split("x")
                    cube = ["/usr/bin/vkcube", "--wsi", "xcb", "--width", width, "--height", height]
                    if args.gamescope == "headless":
                        cube += ["--c", "60"]
                    else:
                        print("Focus the window. Space pauses or resumes the cube. "
                              "Press Escape to finish within 2 minutes.", flush=True)
                    check(f"gvisor-{mode}-cube", cube, mounts=mounts, env=env, timeout=120)
    if failures:
        raise RuntimeError("Failed: " + ", ".join(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true",
                        help="test runsc startup first and show runtime logs on failure")
    parser.add_argument("--lavapipe", action="store_true", help="use a software Vulkan server")
    parser.add_argument("--display", action="store_true", help="also try 60 frames on private Xvfb")
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--xwayland", action="store_true",
                        help="present in a private Xwayland window on Wayland without gamescope")
    window.add_argument("--gamescope", nargs="?", const="wayland", choices=("wayland", "headless"),
                        help="run the game or cube in nested gamescope (60 frames for the headless cube)")
    parser.add_argument("--size", default="800x600", metavar="WxH",
                        help="size of the --xwayland window (default 800x600). "
                             "Set the game's own resolution to match")
    parser.add_argument("--dmabuf", action="store_true",
                        help="enable DMA-BUF import in a locally patched runsc")
    parser.add_argument("--check-frames", action="store_true",
                        help="sample the game's X11 pixels before desktop presentation")
    parser.add_argument("--audio", action="store_true",
                        help="connect the game to the playback-only sandbox-pulse server")
    windows = parser.add_mutually_exclusive_group()
    windows.add_argument("--proton", type=Path, metavar="DIR",
                         help="use a trusted DWProton install for the 64-bit D3D11 test or game")
    windows.add_argument("--dxvk", action="store_true",
                        help="run a 64-bit Windows D3D11 test or --game executable with Wine and DXVK")
    parser.add_argument("--game", nargs=argparse.REMAINDER, metavar="ARG",
                        help="run a trusted game instead of the cube. "
                             "Use --game DIR /game/PROGRAM [ARGS...] last")
    args = parser.parse_args()
    size = re.fullmatch(r"([1-9]\d{2,3})x([1-9]\d{2,3})", args.size)
    if not size or int(size[1]) < 800 or int(size[2]) < 600:
        parser.error("--size needs WxH of at least 800x600")
    if args.size != "800x600" and not args.xwayland:
        parser.error("--size requires --xwayland")
    runner = "--proton" if args.proton else "--dxvk" if args.dxvk else None
    args.d3d11 = bool(runner) and args.game is None
    if runner:
        if not (args.gamescope or args.xwayland):
            parser.error(f"{runner} requires --xwayland or --gamescope")
        required = [HERE / "gvisor/dxvk.sh"]
        if args.proton:
            args.proton = args.proton.resolve()
            if Path.home().resolve().is_relative_to(args.proton):
                parser.error("give a dedicated Proton directory")
            for name in ("proton", "files/bin/wine", "files/bin/wineserver"):
                path = args.proton / name
                if not path.is_file() or not os.access(path, os.X_OK):
                    parser.error(f"--proton needs an executable {path}")
        else:
            required.extend((DXVK / "d3d11.dll", DXVK / "dxgi.dll", Path("/usr/share/wine/wine.inf")))
        for path in required:
            if not path.is_file():
                parser.error(f"{runner} needs {path}")
        if args.d3d11:
            if not (HERE / "gvisor/d3d11.c").is_file():
                parser.error(f"{runner} needs virtual-gpu/gvisor/d3d11.c for the built-in test")
            args.check_frames = True
    args.pulse_socket = None
    if args.audio:
        if not args.game:
            parser.error("--audio requires --game")
        if not (HERE / "gvisor/pulse.py").is_file():
            parser.error("--audio needs virtual-gpu/gvisor/pulse.py")
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime or not Path(runtime).is_absolute():
            parser.error("--audio requires XDG_RUNTIME_DIR")
        pulse = Path(runtime) / "sandbox-pulse" / "native"
        if pulse.parent.is_symlink() or pulse.is_symlink() or not pulse.is_socket():
            parser.error(f"--audio needs the playback-only sandbox-pulse socket at {pulse}")
        try:
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(2)
                probe.connect(str(pulse))
        except OSError as exc:
            parser.error(f"cannot connect to sandbox-pulse at {pulse}: {exc}")
        args.pulse_socket = pulse
    if args.check_frames and not (args.game or args.d3d11):
        parser.error("--check-frames requires --game")
    if args.check_frames and not (HERE / "dri3_open_probe.py").is_file():
        parser.error("--check-frames needs virtual-gpu/dri3_open_probe.py")
    if args.game is not None:
        if not (args.gamescope or args.xwayland) or len(args.game) < 2 or not all(args.game[:2]):
            parser.error("use --gamescope or --xwayland followed by --game DIR /game/PROGRAM [ARGS...]")
        folder = Path(args.game[0]).resolve()
        if not folder.is_dir() or Path.home().resolve().is_relative_to(folder):
            parser.error("give a dedicated game folder")
        args.game[0] = folder
        if runner:
            exe = Path(args.game[1])
            if not exe.is_relative_to("/game") or ".." in exe.parts or exe.suffix.lower() != ".exe":
                parser.error(f"{runner} needs a 64-bit Windows program at /game/PROGRAM.exe")
    if os.getuid() == 0:
        parser.error("run as an ordinary user")
    tools = ["runsc", "cc", "bwrap", "virgl_test_server"]
    if args.display:
        tools.extend(["Xvfb", "vkcube"])
    if args.gamescope or args.xwayland:
        if not args.dmabuf:
            parser.error("--gamescope and --xwayland require --dmabuf")
        if args.gamescope:
            if not os.access(HERE / "xwayland-no-glamor", os.X_OK):
                parser.error("--gamescope needs the executable virtual-gpu/xwayland-no-glamor")
            tools.append("gamescope")
        if args.gamescope != "headless" and not (
                os.environ.get("WAYLAND_DISPLAY") and os.environ.get("XDG_RUNTIME_DIR")):
            parser.error("a visible window needs a Wayland session")
        tools.append("Xwayland")
        if runner:
            if args.dxvk:
                tools.extend(["/usr/bin/wine", "/usr/bin/wineserver"])
            if args.d3d11:
                tools.append(MINGW)
        elif not args.game:
            tools.append("vkcube")
    for tool in tools:
        if not shutil.which(tool):
            parser.error(f"missing executable: {tool}")
    for icd in [VENUS] + ([LVP] if args.lavapipe or args.display else []):
        if not icd.is_file():
            parser.error(f"missing {icd}")
    for path in [SECURITY / "sandbox-seccomp", SECURITY / "sandbox-landlock", HERE.parent / "src/sandbox-game"]:
        if not path.is_file():
            parser.error(f"missing {path}")
    for folder in [args.proton] + (args.game[:1] if args.game else []):
        if folder:
            refuse_sockets(folder)
    limit()
    confine()
    subprocess.run(["runsc", "--version"], check=True)
    if args.dmabuf:
        flags = subprocess.run(["runsc", "flags"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True)
        if "-venus-dmabuf" not in flags.stdout:
            parser.error("--dmabuf needs the runsc built by virtual-gpu/gvisor/build-runsc.sh")
    if args.lavapipe and not os.access("/dev/udmabuf", os.R_OK | os.W_OK):
        parser.error("Lavapipe needs read/write access to /dev/udmabuf for DMA-BUF export")
    with tempfile.TemporaryDirectory(prefix="gv-", dir=os.environ.get("XDG_RUNTIME_DIR")) as folder:
        tmp = Path(folder).resolve()
        (tmp / "socket").mkdir(mode=0o700)
        if args.debug:
            print("\n== gvisor-startup (/usr/bin/true, no GPU or socket)", flush=True)
            try:
                code = sandbox(tmp, "gvisor-startup", ["/usr/bin/true"], {}, {}, debug=True)
            except subprocess.TimeoutExpired:
                raise SystemExit("gvisor-startup: timeout") from None
            if code:
                raise SystemExit(f"gvisor-startup: FAIL ({code})")
            print("gvisor-startup: PASS", flush=True)
        cc = ["cc", "-O2", "-Wall", "-Wextra"]
        subprocess.run([*cc, HERE.parent / "microvm/sandbox-vm-gpu-probe.c", "-ldl",
                        "-o", tmp / "fence"], check=True)
        subprocess.run([*cc, HERE / "venus-readback.c", "-lvulkan", "-o", tmp / "readback"], check=True)
        if args.d3d11:
            game = tmp / "game"
            game.mkdir()
            subprocess.run([MINGW, "-O2", "-Wall", "-Wextra", HERE / "gvisor/d3d11.c",
                            "-ld3d11", "-ld3dcompiler", "-o", game / "scene.exe"], check=True)
            args.game = [game, "/game/scene.exe"]
        if args.dmabuf and args.lavapipe:
            subprocess.run([*cc, HERE / "gvisor/check-import.c", "-o", tmp / "import"], check=True)
        try:
            checks(tmp, args)
        except RuntimeError as exc:
            for log in tmp.glob("*.log"):
                if log.name == "xvfb.log" and "Xvfb" not in str(exc):
                    continue
                diagnostics = log.read_text(errors="replace").splitlines()
                lines = [line for line in diagnostics if "client context created" not in line
                         and "VTEST_CLIENT_DISCONNECTED" not in line]
                if lines:
                    print(f"--- {log.name} ---", file=sys.stderr)
                    for line in lines[-60:]:
                        print(line, file=sys.stderr)
            raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
