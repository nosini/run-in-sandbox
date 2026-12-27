"""The host side of the gVisor checks: environment, cleanup and X replies."""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

VIRTUAL_GPU = Path(__file__).resolve().parents[1] / "virtual-gpu"
CHECK = str(VIRTUAL_GPU / "gvisor-venus-check.py")
check = runpy.run_path(CHECK)
x11 = runpy.run_path(str(VIRTUAL_GPU / "dri3_open_probe.py"))


class Launch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_runtime_sees_only_the_mounts(self):
        tools, game = self.tmp / "tools", self.tmp / "game"
        for path in (tools, game):
            path.mkdir()
        (tools / "runsc").touch(mode=0o755)
        client = mock.Mock(return_value=0)
        with mock.patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"), \
                mock.patch.dict(check["sandbox"].__globals__, run_client=client):
            check["sandbox"](self.tmp, "run", ["/game/run"], {}, {}, game_dir=game)
        command, _, _, env = client.call_args.args
        self.assertEqual(env, {"PATH": "/usr/bin:/bin"})
        outer = [str(arg) for arg in command[command.index("bwrap"):command.index("/runtime/runsc")]]
        for option in ("--unshare-all", "--unshare-user", "--clearenv", "--seccomp", "--die-with-parent"):
            self.assertIn(option, outer)
        mounts = json.loads((self.tmp / "config.json").read_text())["mounts"]
        self.assertIn("size=4g", mounts[0]["options"])
        binds = {outer[i + 2]: outer[i + 1] for i, arg in enumerate(outer) if arg == "--ro-bind"}
        for mount in mounts[1:]:
            self.assertRegex(mount["source"], r"^/mounts/\d+$")
            self.assertIn(mount["source"], binds)
        self.assertIn(str(game), binds.values())
        # Only the logs are writable.
        self.assertEqual([outer[i + 2] for i, arg in enumerate(outer) if arg == "--bind"], ["/logs"])

    def test_helpers_run_under_seccomp_and_landlock(self):
        args = ["bwrap", "--ro-bind", "/a", "/a1", "--setenv", "--bind", "--bind", "--bind", "/b", "/b1",
                "--proc", "/proc", "--perms", "0700", "--dir", "/d"]
        command = [str(arg) for arg in check["confined"](self.tmp, args, ["server", "--ro"], "--venus")]
        self.assertGreater((self.tmp / "seccomp--venus.bpf").stat().st_size, 0)
        self.assertEqual(command[4:7], ["bwrap", "--seccomp", "9"])
        landlock = command[command.index("--") + 1:]
        self.assertEqual(landlock[3:], ["--ro", "/run/sandbox-landlock", "--ls", "/", "--ro", "/a1", "--rw", "/b1",
                                        "--ro", "/proc", "--rw", "/d", "--require", "fs,scope", "--",
                                        "server", "--ro"])

    def test_failure_report_does_not_follow_links(self):
        secret = self.tmp / "secret"
        secret.write_text("private")
        logs = self.tmp / "logs"
        logs.mkdir()
        (logs / "panic.txt").symlink_to(secret)
        with contextlib.redirect_stderr(io.StringIO()) as output:
            check["report_failure"](logs, False)
        self.assertEqual(output.getvalue(), "")

    def test_sockets_in_the_game_folder_refused(self):
        (self.tmp / "data").mkdir()
        check["refuse_sockets"](self.tmp)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(self.tmp / "data/control"))
            with self.assertRaisesRegex(SystemExit, "control"):
                check["refuse_sockets"](self.tmp)

    def test_restricted_wayland_socket(self):
        """A compositor without the protocol gets a warning, not a failure."""
        with socket.socket(socket.AF_UNIX) as listener:
            path = self.tmp / "wayland-0"
            listener.bind(str(path))
            listener.listen()

            def compositor():
                conn, _ = listener.accept()
                with conn:
                    # get_registry, then sync, whose callback is object 3
                    conn.recv(4096)
                    conn.sendall(struct.pack("=III", 3, 12 << 16, 0))
                    conn.recv(4096)

            threading.Thread(target=compositor, daemon=True).start()
            with mock.patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.tmp), WAYLAND_DISPLAY=path.name), \
                    contextlib.redirect_stderr(io.StringIO()) as output, check["desktop"](self.tmp) as result:
                self.assertEqual(result, path)
        self.assertIn("security-context-v1", output.getvalue())

    def test_sigterm_stops_services_and_removes_files(self):
        script = """
import runpy, sys, tempfile, time
check = runpy.run_path(sys.argv[1])
check["confine"]()
with tempfile.TemporaryDirectory(dir=sys.argv[2]), check["service"](["sleep", "60"]) as proc:
    print(proc.pid, flush=True)
    time.sleep(60)
"""
        with subprocess.Popen([sys.executable, "-I", "-c", script, CHECK, self.tmp],
                              stdout=subprocess.PIPE, text=True) as proc:
            service = int(proc.stdout.readline())
            limit = Path(f"/proc/{service}/limits").read_text()
            proc.terminate()
            code = proc.wait(timeout=10)
        try:
            os.kill(service, signal.SIGKILL)
        except ProcessLookupError:
            pass
        else:
            self.fail("The service is still running")
        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.assertRegex(limit, r"Max core file size +1 +1 ")


def bwrap_works():
    return not subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "--proc", "/proc", "true"],
                              stderr=subprocess.DEVNULL).returncode


@unittest.skipUnless(bwrap_works(), "bwrap cannot start here")
class SoundRelay(unittest.TestCase):
    def test_bytes_pass_and_descriptors_do_not(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX) as server:
            tmp = Path(folder)
            server.bind(str(tmp / "pulse"))
            server.listen()
            server.settimeout(5)
            with check["audio_relay"](tmp, tmp / "pulse") as path, contextlib.ExitStack() as stack:
                def client():
                    conn = stack.enter_context(socket.socket(socket.AF_UNIX))
                    conn.settimeout(5)
                    conn.connect(str(path))
                    return conn
                first = client()
                peer = stack.enter_context(server.accept()[0])
                peer.settimeout(5)
                for sender, receiver in ((first, peer), (peer, first)):
                    socket.send_fds(sender, [b"data"], [0])
                    data, fds, _, _ = socket.recv_fds(receiver, 16, 4)
                    self.assertEqual((data, fds), (b"data", []))
                for _ in range(15):
                    client()
                    stack.enter_context(server.accept()[0])
                self.assertEqual(client().recv(1), b"")


class Replies(unittest.TestCase):
    def test_oversized_reply_refused(self):
        for kind in (1, 35):
            client, server = socket.socketpair()
            with client, server:
                server.sendall(struct.pack("<BxHI24x", kind, 1, (64 << 20) // 4 + 1))
                server.shutdown(socket.SHUT_WR)
                with self.assertRaisesRegex(RuntimeError, "oversized"):
                    x11["reply"](client, [])


if __name__ == "__main__":
    unittest.main()
