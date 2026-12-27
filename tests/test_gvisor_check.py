"""The host side of the gVisor checks: environment, cleanup and X replies."""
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

    def test_runsc_environment_and_tmp_size(self):
        tools = self.tmp / "tools"
        tools.mkdir()
        # Leftover state makes the launcher call runsc delete as well.
        (self.tmp / "state").mkdir()
        (self.tmp / "state/game_1.state").touch()
        (tools / "runsc").write_text(f"#!/bin/sh\n/usr/bin/env >> {self.tmp}/env\n")
        (tools / "runsc").chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}", LEAK="secret"):
            check["sandbox"](self.tmp, "game", ["/game/run"], {}, {}, game_dir=self.tmp)
        env = (self.tmp / "env").read_text()
        self.assertEqual(env.count("PATH=/usr/bin:/bin\n"), 2)
        self.assertNotIn("LEAK", env)
        mounts = json.loads((self.tmp / "config.json").read_text())["mounts"]
        options, = [m["options"] for m in mounts if m["destination"] == "/tmp"]
        self.assertIn("size=4g", options)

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
