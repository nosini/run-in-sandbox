#!/usr/bin/env python3
"""Compare SuperTuxKart's own race FPS. Run in a Wayland session."""
import argparse
import contextlib
import csv
import os
from pathlib import Path
import re
import runpy
import statistics
import subprocess
import tempfile
from types import SimpleNamespace

probe = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("gvisor-venus-check.py"))))
MODES = ("direct", "venus", "gvisor", "microvm")
DATA = Path("/usr/share/supertuxkart")
GAME = ["/usr/bin/supertuxkart", "--render-driver=vulkan", "--screensize=800x600",
        "--numkarts=2", "--track=lighthouse", "--profile-time=5", "--seed=1"]
ENV = dict(SDL_VIDEODRIVER="x11", SDL_AUDIODRIVER="dummy", ALSOFT_DRIVERS="null",
           MESA_SHADER_CACHE_DISABLE="true", MESA_VK_WSI_DEBUG="sw", LANG="C.UTF-8")


def launch(mode, tmp, software, capture):
    if mode == "microvm":
        cmd = ["sandbox-game", "--microvm", "--require", "microvm", "--wayland", "--name", capture]
        for key, value in ENV.items():
            cmd.extend(["--env", f"{key}={value}"])
        return probe.run_client([*cmd, DATA, "/bin/sh", "-c", 'cd /game && exec "$@"', "sh", *GAME],
                                tmp, 300)

    for name in ("rootfs", "state", "socket"):
        (tmp / name).mkdir(mode=0o700)
    with contextlib.ExitStack() as stack:
        mounts, display = stack.enter_context(probe.xwayland(tmp))
        env = dict(ENV, HOME="/tmp", USER="player", XDG_RUNTIME_DIR="/tmp",
                   PATH="/usr/bin:/bin", DISPLAY=display)
        if mode != "direct":
            stack.enter_context(probe.venus_server(tmp, software))
            mounts["/socket"] = tmp / "socket"
            env.update(VK_DRIVER_FILES=str(probe.VENUS), VN_DEBUG="vtest",
                       VTEST_SOCKET_NAME="/socket/venus")
        if mode == "gvisor":
            return probe.sandbox(tmp, "stk", GAME, env, mounts, dmabuf=True, game_dir=DATA, timeout=300)

        cmd = probe.base_sandbox() if mode == "venus" or software else probe.gpu_sandbox(False)
        if mode == "direct" and software:
            env["VK_DRIVER_FILES"] = str(probe.LVP)
        mounts.update({"/game": DATA, "/etc/fonts": "/etc/fonts"})
        cmd += ["--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib"]
        for dst, src in mounts.items():
            cmd.extend(["--ro-bind", src, dst])
        for key, value in env.items():
            cmd.extend(["--setenv", key, value])
        return probe.run_client([*cmd, "--chdir", "/game", "--", *GAME], tmp, 300)


def parse(log, mode, software):
    gpu = re.search(r"Vulkan renderer: ([^\r\n]+)", log)
    profile = re.search(r"Number of frames: (\d+) time ([\d.]+), Average FPS: ([\d.]+)", log)
    if not gpu or not profile:
        raise ValueError("missing Vulkan renderer or completed race")
    gpu = gpu[1].strip()
    if ("Virtio-GPU Venus" in gpu) != (mode != "direct"):
        raise ValueError(f"unexpected renderer {gpu}")
    if bool(re.search("llvmpipe|lavapipe", gpu, re.I)) != software:
        raise ValueError(f"unexpected software/hardware selection {gpu}")
    frames, seconds, fps = int(profile[1]), float(profile[2]), float(profile[3])
    if min(frames, seconds, fps) <= 0:
        raise ValueError("empty race")
    return gpu, frames, seconds, fps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3, help="measured rounds after one warm-up")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--lavapipe", action="store_true", help="software smoke test, excludes microVM")
    args = parser.parse_args()
    modes = list(dict.fromkeys(args.modes))
    if args.lavapipe and "microvm" in modes:
        modes.remove("microvm")
    if args.runs < 1 or not modes:
        parser.error("need at least one mode and one measured round")
    if not os.getenv("WAYLAND_DISPLAY") or not os.getenv("XDG_RUNTIME_DIR"):
        parser.error("run in a Wayland session")
    out = Path(tempfile.mkdtemp(prefix="stk-", dir=".")).resolve()
    print(f"Results in {out}", flush=True)
    results = {m: [] for m in modes}
    renderers = {}
    failed = set()
    with (out / "results.csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(["round", "mode", "renderer", "frames", "seconds", "fps"])
        for n in range(args.runs + 1):
            start = max(n - 1, 0) % len(modes)
            for mode in modes[start:] + modes[:start]:
                if mode in failed:
                    continue
                print(f"{n or 'warmup'} {mode}", end=" ", flush=True)
                path = out / f"{n}-{mode}.log"
                try:
                    with tempfile.TemporaryDirectory(dir=os.environ["XDG_RUNTIME_DIR"]) as folder:
                        tmp = Path(folder)
                        with path.open("w") as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                            try:
                                code = launch(mode, tmp, args.lavapipe, out.name)
                            finally:
                                for extra in tmp.glob("*.log"):
                                    print(extra.read_text(errors="replace")[-2000:])
                    if code:
                        raise ValueError(f"exit {code}")
                    row = parse(path.read_text(errors="replace"), mode, args.lavapipe)
                    if renderers.setdefault(mode, row[0]) != row[0]:
                        raise ValueError("renderer changed between runs")
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    failed.add(mode)
                    print(f"FAILED ({exc}) see {path}", flush=True)
                    continue
                print(f"{row[-1]:.2f} FPS ({row[0]})", flush=True)
                writer.writerow([n, mode, *row])
                stream.flush()
                if n:
                    results[mode].append(row[-1])
    medians = {m: statistics.median(v) for m, v in results.items() if m not in failed}
    for mode, fps in medians.items():
        values = results[mode]
        print(f"{mode:10} median {fps:.2f} FPS (range {min(values):.2f}–{max(values):.2f})")
    if "venus" in medians and "gvisor" in medians:
        if renderers["venus"] != renderers["gvisor"]:
            print("Different Venus devices, skipping FPS comparison")
            return 1
        print(f"gVisor vs bwrap Venus: {100 * (medians['gvisor']/medians['venus'] - 1):+.1f}% FPS")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
