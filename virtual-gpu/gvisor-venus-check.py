#!/usr/bin/env python3
"""Compare native and rootless gVisor Venus clients on one private vtest server.

Run from the checkout on x86-64 openSUSE with runsc (including gvisor-bin),
bubblewrap, gcc, vulkan-devel, libvulkan_virtio and virglrenderer-test-server.
--lavapipe needs libvulkan_lvp and access to /dev/udmabuf. --display also needs
Xvfb, vkcube and libvulkan_lvp. Only the bundled tests run here.
"""
import argparse
import contextlib
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import signal
import struct
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
ICDS = Path("/usr/share/vulkan/icd.d")
VENUS = ICDS / "virtio_icd.x86_64.json"
LVP = ICDS / "lvp_icd.x86_64.json"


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
    command = ["Xvfb", "-displayfd", "1", "-screen", "0", "640x480x24",
               "-nolisten", "tcp", "-auth", auth]
    with (tmp / "xvfb.log").open("w") as log, service(
            command, stdout=subprocess.PIPE, stderr=log) as xvfb:
        if not select.select([xvfb.stdout], [], [], 10)[0]:
            raise RuntimeError("Xvfb did not start")
        number = xvfb.stdout.readline().strip()
        if not number.isdigit():
            raise RuntimeError("Xvfb did not return a display number")
        number = int(number)
        name = f":{number}"
        sock = f"/tmp/.X11-unix/X{number}"
        yield {sock: sock, "/auth": auth}, dict(DISPLAY=name, XAUTHORITY="/auth",
                                                MESA_VK_WSI_DEBUG="sw")


def renderer(tmp, software):
    args = ["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
            "--tmpfs", "/tmp", "--bind", tmp / "socket", "/socket", "--clearenv",
            "--setenv", "HOME", "/tmp", "--setenv", "XDG_RUNTIME_DIR", "/tmp"]
    if software:
        args += ["--setenv", "VK_DRIVER_FILES", LVP]
        if not os.access("/dev/udmabuf", os.R_OK | os.W_OK):
            raise RuntimeError("Lavapipe needs read/write access to /dev/udmabuf for DMA-BUF export")
        args += ["--dev-bind", "/dev/udmabuf", "/dev/udmabuf"]
    else:
        nodes = list(Path("/dev/dri").glob("renderD*"))
        if not nodes:
            raise RuntimeError("No render node. Use --lavapipe for a software server.")
        args += ["--ro-bind", "/sys", "/sys", "--setenv", "VK_LOADER_DRIVERS_DISABLE", "*lvp*"]
        for node in nodes:
            args += ["--dev-bind", node, node]
    return args + ["--", shutil.which("virgl_test_server"), "--venus", "--no-virgl",
                   "--socket-path", "/socket/venus"]


def sandbox(tmp, label, command, env, mounts):
    # runsc bwrap in release-20261226.0 loses --host-uds=open when it
    # re-execs runsc. Use the rootless OCI path with an empty root instead.
    paths = {"/usr/lib64": "/usr/lib64", "/lib64": "/lib64",
             "/usr/share/vulkan/icd.d": ICDS, **mounts}
    executable = Path(command[0])
    paths[command[0]] = tmp / executable.name if executable.parent == Path("/test") else executable
    spec = {
        "ociVersion": "1.0.2",
        "root": {"path": "rootfs", "readonly": True},
        "process": {"args": command, "env": [f"{k}={v}" for k, v in env.items()],
                    "cwd": "/", "noNewPrivileges": True, "user": {"uid": 0, "gid": 0}},
        "mounts": [{"destination": dst, "type": "bind", "source": str(Path(src).resolve()),
                    "options": ["bind", "ro", "nosuid", "nodev"]} for dst, src in paths.items()],
        "linux": {"namespaces": [{"type": kind} for kind in ("mount", "pid", "ipc", "uts", "network")]},
    }
    (tmp / "config.json").write_text(json.dumps(spec))
    logs = tmp / label
    logs.mkdir()
    runsc = [str(Path(shutil.which("runsc")).resolve()), f"--root={tmp}/state", "--rootless", "--ignore-cgroups",
             "--platform=systrap", "--network=none", "--host-uds=open"]
    try:
        return subprocess.run([*runsc, f"--debug-log={logs}/", "run", label],
                              cwd=tmp, timeout=30).returncode
    finally:
        if any((tmp / "state").glob(f"{label}_*.state")):
            subprocess.run([*runsc, "delete", "--force", label], cwd=tmp, timeout=10)
        for log in logs.glob("*.txt"):
            for line in log.read_text(errors="replace").splitlines():
                if any(msg in line for msg in ("cannot import host fd", "Error creating file from host FD",
                                               "FATAL ERROR")):
                    print(line)


def checks(tmp, args):
    failures = []
    common = dict(HOME="/tmp", XDG_RUNTIME_DIR="/tmp", PATH="/usr/bin",
                  MESA_SHADER_CACHE_DISABLE="true", VK_DRIVER_FILES=str(VENUS), VN_DEBUG="vtest")
    socket = tmp / "socket" / "venus"
    guest = dict(common, VTEST_SOCKET_NAME="/socket/venus")

    def check(label, command, *, native=False, env=guest, mounts=None):
        print(f"\n== {label}", flush=True)
        try:
            if native:
                code = subprocess.run(command, env=dict(env, VTEST_SOCKET_NAME=str(socket)),
                                      timeout=30).returncode
            else:
                code = sandbox(tmp, label, command, env, mounts or {"/socket": socket.parent})
        except subprocess.TimeoutExpired:
            code = "timeout"
        print(f"{label}: " + (f"FAIL ({code})" if code else "PASS"), flush=True)
        if code:
            failures.append(label)
        return not code

    with (tmp / "server.log").open("w") as log, service(renderer(tmp, args.lavapipe),
                                                        stdout=log, stderr=log) as server:
        for _ in range(100):
            if socket.is_socket():
                break
            if server.poll() is not None:
                raise RuntimeError("vtest server exited")
            time.sleep(.05)
        else:
            raise RuntimeError("Timed out waiting for vtest socket")
        if not check("native-fence", [tmp / "fence"], native=True) or not check(
                "native-readback", [tmp / "readback"], native=True):
            raise RuntimeError("Native Venus failed. Cannot evaluate gVisor.")
        check("gvisor-fence", ["/test/fence"])
        mapped = check("gvisor-readback", ["/test/readback"])
        if args.display:
            with display(tmp) as (mounts, xenv):
                cube = ["/usr/bin/vkcube", "--wsi", "xcb", "--c", "60"]
                check("gvisor-software-cube", cube, mounts=mounts,
                      env=dict(xenv, VK_DRIVER_FILES=str(LVP), HOME="/tmp", XDG_RUNTIME_DIR="/tmp",
                               MESA_SHADER_CACHE_DISABLE="true"))
                if mapped:
                    check("gvisor-venus-cube", cube, env=dict(guest, **xenv),
                          mounts={**mounts, "/socket": socket.parent})
                else:
                    print("Skipping Venus cube because readback failed", flush=True)
    if failures:
        raise RuntimeError("Failed: " + ", ".join(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lavapipe", action="store_true", help="use a software Vulkan server")
    parser.add_argument("--display", action="store_true", help="also try 60 frames on private Xvfb")
    args = parser.parse_args()
    if os.getuid() == 0:
        parser.error("run as an ordinary user")
    tools = ["runsc", "cc", "bwrap", "virgl_test_server"]
    if args.display:
        tools.extend(["Xvfb", "vkcube"])
    for tool in tools:
        if not shutil.which(tool):
            parser.error(f"{tool} missing from PATH")
    for icd in [VENUS] + ([LVP] if args.lavapipe or args.display else []):
        if not icd.is_file():
            parser.error(f"missing {icd}")
    subprocess.run(["runsc", "--version"], check=True)
    with tempfile.TemporaryDirectory(prefix="gv-", dir=os.environ.get("XDG_RUNTIME_DIR")) as folder:
        tmp = Path(folder).resolve()
        for name in ("rootfs", "state", "socket"):
            (tmp / name).mkdir(mode=0o700)
        cc = ["cc", "-O2", "-Wall", "-Wextra"]
        subprocess.run([*cc, HERE.parent / "microvm/sandbox-vm-gpu-probe.c", "-ldl",
                        "-o", tmp / "fence"], check=True)
        subprocess.run([*cc, HERE / "venus-readback.c", "-lvulkan", "-o", tmp / "readback"], check=True)
        try:
            checks(tmp, args)
        except RuntimeError as exc:
            for log in tmp.glob("*.log"):
                if log.name == "xvfb.log" and "Xvfb" not in str(exc):
                    continue
                diagnostics = log.read_text(errors="replace").splitlines()
                for line in diagnostics[-20:]:
                    if "client context created" not in line and "VTEST_CLIENT_DISCONNECTED" not in line:
                        print(line, flush=True)
            raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
