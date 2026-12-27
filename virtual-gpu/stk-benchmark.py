#!/usr/bin/env -S python3 -I
"""Compare SuperTuxKart render-loop timings. Run in a Wayland session."""
import argparse
import contextlib
import csv
import math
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


SIZES = ("640x360", "800x600", "1280x720", "1920x1080", "2560x1440")


def workload(heavy, seconds, size):
    game = ["/usr/bin/supertuxkart", "--render-driver=vulkan", f"--screensize={size}",
            "--track=lighthouse", f"--profile-time={seconds}", "--seed=1", "--fps-debug"]
    if heavy:
        game += ["--numkarts=16", "--enable-hd-textures", "--enable-particles",
                 "--enable-animated-characters", "--anisotropic=16", "--shadows=2048"]
    else:
        game.append("--numkarts=2")
    # Keep per-frame logging off the VM serial console during the race.
    return ["/bin/sh", "-c",
                  'cd /game || exit 1; "$@" >/tmp/race.log 2>&1; rc=$?; cat /tmp/race.log; exit "$rc"',
                  "sh", *game]


ENV = dict(MESA_VK_WSI_PRESENT_MODE="immediate",
           SDL_VIDEODRIVER="x11", SDL_AUDIODRIVER="dummy", ALSOFT_DRIVERS="null",
           MESA_SHADER_CACHE_DISABLE="true", MESA_VK_WSI_DEBUG="sw", LANG="C.UTF-8")


def launch(mode, tmp, software, capture, size, game, binary=None):
    if mode == "microvm":
        cmd = ["sandbox-game", "--microvm", "--require", "microvm", "--wayland", "--name", capture]
        for key, value in ENV.items():
            cmd.extend(["--env", f"{key}={value}"])
        return probe.run_client([*cmd, DATA, *game], tmp, 300)

    for name in ("rootfs", "state", "socket"):
        (tmp / name).mkdir(mode=0o700)
    with contextlib.ExitStack() as stack:
        mounts, display = stack.enter_context(probe.xwayland(tmp, size))
        env = dict(ENV, HOME="/tmp", USER="player", XDG_RUNTIME_DIR="/tmp",
                   PATH="/usr/bin:/bin", DISPLAY=display)
        if mode != "direct":
            stack.enter_context(probe.venus_server(tmp, software))
            mounts["/socket"] = tmp / "socket"
            env.update(VK_DRIVER_FILES=str(probe.VENUS), VN_DEBUG="vtest",
                       VTEST_SOCKET_NAME="/socket/venus")
        if binary:
            mounts["/timing"] = binary
        if mode == "gvisor":
            return probe.sandbox(tmp, "stk", game, env, mounts, dmabuf=True, game_dir=DATA, timeout=300)

        cmd = probe.base_sandbox() if mode == "venus" or software else probe.gpu_sandbox(False)
        if mode == "direct" and software:
            env["VK_DRIVER_FILES"] = str(probe.LVP)
        mounts.update({"/game": DATA, "/etc/fonts": "/etc/fonts"})
        cmd += ["--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib"]
        for dst, src in mounts.items():
            cmd.extend(["--ro-bind", src, dst])
        for key, value in env.items():
            cmd.extend(["--setenv", key, value])
        return probe.run_client([*cmd, "--chdir", "/game", "--", *game], tmp, 300)


def parse(log, mode, software, size, seconds, heavy):
    gpu = re.search(r"Vulkan renderer: ([^\r\n]+)", log)
    if not gpu or "profile: Number of frames:" not in log:
        raise ValueError("missing Vulkan renderer or completed race")
    if "larger than your screen" in log:
        raise ValueError("game reduced the resolution to fit the display")
    karts = 16 if heavy else 2
    if f"choose to use {size}" not in log or f"Nb of karts={karts}," not in log:
        raise ValueError("unexpected race settings")
    if re.search(r"(Invalid|Unsupported) MESA_VK_WSI_PRESENT_MODE", log):
        raise ValueError("Mesa rejected immediate presentation")
    gpu = gpu[1].strip()
    if ("Virtio-GPU Venus" in gpu) != (mode != "direct"):
        raise ValueError(f"unexpected renderer {gpu}")
    if bool(re.search("llvmpipe|lavapipe", gpu, re.I)) != software:
        raise ValueError(f"unexpected software/hardware selection {gpu}")
    # STK 1.5 ProfileWorld counts physics updates. --fps-debug instead
    # reports one wall-clock interval per main loop, before dt is clamped.
    samples = [(float(t), float(dt)) for t, dt in re.findall(
        r"fps: time ([\d.]+) distance \S+ dt ([\d.]+) fps", log) if float(t) > 0]
    if not samples or samples[0][0] > .25 or samples[-1][0] < seconds - .25:
        raise ValueError("missing or incomplete render timings")
    if any(b[0] < a[0] or b[0] - a[0] > .1 for a, b in zip(samples, samples[1:])):
        raise ValueError("gap in race timing log")
    return gpu, samples


def metrics(samples):
    times = sorted(dt for _, dt in samples)
    if len(times) < 100 or times[0] <= 0:
        raise ValueError("need at least 100 positive frame intervals")
    count = len(times)
    slow = times[-math.ceil(count / 100):]
    elapsed = math.fsum(times)
    return (count, elapsed, count / elapsed, 1 / statistics.mean(slow),
            1000 * times[math.ceil(count * .99) - 1], 1000 * times[-1])


def probes(out, sizes, software, cached):
    binary = out / "timing"
    source = Path(__file__).with_name("venus-readback.c")
    defines = ["-DTIMING"]
    if cached:
        defines.append("-DREQUIRE_CACHED")
    subprocess.run(["cc", "-O2", "-Wall", "-Wextra", *defines, source,
                    "-lvulkan", "-lxcb", "-o", binary], check=True)
    failed = False
    for size in sizes:
        for mode in ("venus", "gvisor"):
            print(f"== {size} {mode}", flush=True)
            with tempfile.TemporaryDirectory(dir=os.environ["XDG_RUNTIME_DIR"]) as folder:
                tmp = Path(folder)
                with (out / f"{size}-{mode}.log").open("w") as log, contextlib.redirect_stdout(log):
                    code = launch(mode, tmp, software, out.name, size, ["/timing", size], binary)
                print((out / f"{size}-{mode}.log").read_text(), end="", flush=True)
                if code:
                    print(f"FAILED (exit {code})")
                    failed = True
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3, help="measured rounds after one warm-up")
    parser.add_argument("--modes", nargs="+", choices=MODES, default=MODES)
    parser.add_argument("--lavapipe", action="store_true", help="software smoke test, excludes microVM")
    parser.add_argument("--heavy", action="store_true", help="1920x1080 with 16 karts and higher detail")
    parser.add_argument("--seconds", type=int, default=10, choices=range(5, 31), metavar="5-30")
    parser.add_argument("--cached", action="store_true", help="require host-cached readback memory in --probe")
    parser.add_argument("--probe", action="store_true", help="time offscreen clears, memory copies and X11 uploads")
    parser.add_argument("--sizes", nargs="+", choices=SIZES,
                        help="vary resolution only, keeping the selected race preset")
    args = parser.parse_args()
    if args.cached and not args.probe:
        parser.error("--cached requires --probe")
    modes = list(dict.fromkeys(args.modes))
    if args.lavapipe and "microvm" in modes:
        modes.remove("microvm")
    if args.runs < 1 or not modes:
        parser.error("need at least one mode and one measured round")
    if not os.getenv("WAYLAND_DISPLAY") or not os.getenv("XDG_RUNTIME_DIR"):
        parser.error("run in a Wayland session")
    probe.confine()
    out = Path(tempfile.mkdtemp(prefix="stk-", dir=".")).resolve()
    print(f"Results in {out}", flush=True)
    sizes = list(dict.fromkeys(args.sizes or ["1920x1080" if args.heavy else "800x600"]))
    if args.probe:
        return probes(out, sizes, args.lavapipe, args.cached)
    failed = False
    summary = []
    for size in sizes:
        folder = out if len(sizes) == 1 else out / size
        folder.mkdir(exist_ok=True)
        medians, error = measure(args, modes, folder, size, out.name)
        failed |= error
        summary.append((size, medians))
    if len(sizes) > 1:
        print("Median FPS and pixel rate by resolution")
        for size, medians in summary:
            pixels = math.prod(map(int, size.split("x")))
            for mode, fps in medians.items():
                print(f"{size:10} {mode:8} {fps:7.2f} FPS  {1000/fps:6.2f} ms/frame  "
                      f"{pixels * fps / 1e6:6.1f} MPix/s")
    return int(failed)


def measure(args, modes, out, size, capture):
    game = workload(args.heavy, args.seconds, size)
    print(f"{size}, {args.seconds}s race, requesting immediate presentation", flush=True)
    (out / "command.txt").write_text(" ".join(game[4:]) + "\n")
    results = {m: [] for m in modes}
    lows = {m: [] for m in modes}
    renderers = {}
    failed = set()
    with (out / "results.csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(["round", "mode", "renderer", "frames", "seconds", "fps", "low_1pct_fps", "p99_ms", "worst_ms"])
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
                                code = launch(mode, tmp, args.lavapipe, capture, size, game)
                            finally:
                                for extra in tmp.glob("*.log"):
                                    print(extra.read_text(errors="replace")[-2000:])
                    if code:
                        raise ValueError(f"exit {code}")
                    gpu, samples = parse(path.read_text(errors="replace"), mode, args.lavapipe,
                                         size, args.seconds, args.heavy)
                    with path.with_suffix(".csv").open("w") as data:
                        frames = csv.writer(data)
                        frames.writerow(["race_seconds", "frame_seconds"])
                        frames.writerows(samples)
                    row = (gpu, *metrics(samples))
                    if renderers.setdefault(mode, gpu) != gpu:
                        raise ValueError("renderer changed between runs")
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    failed.add(mode)
                    print(f"FAILED ({exc}) see {path}", flush=True)
                    continue
                _, count, _, fps, low, p99, worst = row
                cap = "above 120" if fps > 121 else "120 cap inconclusive"
                print(f"{fps:.2f} FPS, 1% low {low:.2f}, p99 {p99:.2f} ms, "
                      f"worst {worst:.2f} ms ({count} frames, {cap}, {gpu})", flush=True)
                writer.writerow([n, mode, *row])
                stream.flush()
                if n:
                    results[mode].append(fps)
                    lows[mode].append(low)
    medians = {m: statistics.median(v) for m, v in results.items() if m not in failed}
    for mode, fps in medians.items():
        values = results[mode]
        print(f"{mode:10} median {fps:.2f} FPS (range {min(values):.2f}–{max(values):.2f}), "
              f"median 1% low {statistics.median(lows[mode]):.2f} FPS")
    if "venus" in medians and "gvisor" in medians:
        if renderers["venus"] != renderers["gvisor"]:
            print("Different Venus devices, skipping FPS comparison")
            return {}, True
        print(f"gVisor vs bwrap Venus: {100 * (medians['gvisor']/medians['venus'] - 1):+.1f}% FPS")
    return medians, bool(failed)


if __name__ == "__main__":
    raise SystemExit(main())
