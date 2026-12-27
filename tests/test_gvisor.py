"""sandbox-gvisor: what gVisor is given, and how a game starts and ends in it."""
import contextlib
import io
import json
from pathlib import Path
import runpy
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

GVISOR = Path(__file__).resolve().parents[1] / "virtual-gpu/gvisor"
HELPER = GVISOR / "sandbox-gvisor"
gvisor = runpy.run_path(str(HELPER))


class Folder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)


class Options(unittest.TestCase):
    def test_the_display_command_may_hold_any_word(self):
        options, command = gvisor["parse"](
            ["--display", "3", "gamescope", "--network", "--", "--sound", "--socket", "/a",
             "--share", "/b", "--socket", "/c", "--", "game", "--", "--network"])
        self.assertEqual(options, {"display": ["gamescope", "--network", "--"], "sound": True,
                                   "socket": ["/a", "/c"], "share": ["/b"], "network": False})
        self.assertEqual(command, ["game", "--", "--network"])

    def test_bad_options_refused(self):
        for args in (["--sockets", "/a", "--", "game"], ["--sound", "--"], []):
            with self.assertRaises(gvisor["Failure"]):
                gvisor["parse"](list(args))


class Runtime(Folder):
    def build(self, **options):
        options = {"display": [], "sound": False, "socket": [], "share": [], "network": False, **options}
        work = self.tmp / "work"
        work.mkdir()
        with mock.patch.dict(gvisor["runtime"].__globals__, WORK=work):
            argv, _ = gvisor["runtime"](["game"], {"XDG_RUNTIME_DIR": "/run/user/1000", "A": "b c"},
                                        options, {"/run/venus.sock": "/run/venus.sock"})
        at = argv.index("--")
        return argv[:at], argv[at + 1:], json.loads((work / "bundle/config.json").read_text())

    def test_the_second_sandbox_shows_only_the_game_files(self):
        outer, runsc, config = self.build(share=["/run/tool"])
        for option in ("--unshare-all", "--unshare-user", "--clearenv", "--die-with-parent"):
            self.assertIn(option, outer)
        self.assertNotIn("--share-net", outer)
        self.assertEqual(outer[-4:], ["--remount-ro", "/", "--chdir", "/bundle"])
        binds = {outer[i + 2]: (word, outer[i + 1]) for i, word in enumerate(outer)
                 if word in ("--bind", "--ro-bind")}
        self.assertEqual(binds["/rootfs/usr"], ("--bind", "/usr"))
        for name in ("dev", "proc", "run", "sys", "tmp"):
            self.assertNotIn(f"/rootfs/{name}", binds)
            self.assertIn(("--tmpfs", f"/rootfs/{name}"), list(zip(outer, outer[1:])))
        # Of /run and /tmp there is what gVisor itself needs and what was named.
        shown = {source for _, source in binds.values() if source.startswith(("/run", "/tmp", str(self.tmp)))}
        work = str(self.tmp / "work")
        self.assertEqual(shown, {"/run/sandbox-gvisor/runtime", "/run/sandbox-gvisor/sandbox-gvisor",
                                 "/run/sandbox-gvisor/pulse.py", "/run/tool", "/run/venus.sock",
                                 f"{work}/bundle", f"{work}/logs"})
        for mount in config["mounts"]:
            if mount["type"] == "bind":
                self.assertEqual(binds[mount["source"]][0], "--ro-bind")
                # A folder with something mounted in it can only be bound whole.
                self.assertIn("rbind", mount["options"])
                self.assertIn("ro", mount["options"])
        self.assertIn("--network=none", runsc)
        self.assertIn({"type": "network"}, config["linux"]["namespaces"])
        for option in ("--platform=systrap", "--host-uds=open", "--user-files", "--overlay2=none"):
            self.assertIn(option, runsc)
        self.assertEqual(config["process"]["env"], ["XDG_RUNTIME_DIR=/run/user/1000", "A=b c"])
        self.assertTrue(config["process"]["noNewPrivileges"])

    def test_the_network_is_the_sandbox_one(self):
        outer, runsc, config = self.build(network=True)
        self.assertIn("--share-net", outer)
        self.assertIn("--network=host", runsc)
        self.assertNotIn({"type": "network"}, config["linux"]["namespaces"])

    def test_failure_report_does_not_follow_links(self):
        (self.tmp / "a.txt").write_text("I1 fine\nW1 FATAL ERROR: broken\n")
        (self.tmp / "secret").write_text("panic: from outside\n")
        (self.tmp / "b.txt").symlink_to(self.tmp / "secret")
        (self.tmp / "panic.txt").write_text("panic: here\n")
        with contextlib.redirect_stderr(io.StringIO()) as output:
            gvisor["report"](self.tmp)
        self.assertEqual(output.getvalue(), "gvisor: W1 FATAL ERROR: broken\ngvisor: panic: here\n")


class Output(Folder):
    """run(), with a shell in gVisor's place."""
    def run_client(self, script, display=None):
        code = ("import runpy, subprocess, sys\n"
                f"run = runpy.run_path({str(HELPER)!r})['run']\n"
                f"display = {display!r} and subprocess.Popen(['/bin/sh', '-c', {display!r}])\n"
                f"sys.exit(run(['/bin/sh', '-c', {script!r}], display))\n")
        start = time.monotonic()
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, timeout=30,
                                stdin=subprocess.DEVNULL)
        return result, time.monotonic() - start

    def test_all_output_and_the_exit_code_are_passed_on(self):
        result, _ = self.run_client("seq 1 50000; echo problem >&2; exit 7")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout.split(), [b"%d" % n for n in range(1, 50001)])
        self.assertEqual(result.stderr, b"problem\n")

    def test_a_process_holding_the_output_does_not_keep_it_running(self):
        result, took = self.run_client("sleep 20 & echo done")
        self.assertEqual((result.returncode, result.stdout), (0, b"done\n"))
        self.assertLess(took, 10)

    def test_the_game_is_told_when_its_window_closes(self):
        # The guest ends the game when its input closes.
        result, took = self.run_client("cat; echo saved; exit 3", display="exit 0")
        self.assertEqual((result.returncode, result.stdout), (3, b"saved\n"))
        self.assertLess(took, 2.5)

    def test_a_game_that_stays_is_killed(self):
        result, took = self.run_client("exec sleep 25", display="exit 0")
        self.assertEqual(result.returncode, (-signal.SIGKILL) & 0xff)
        self.assertGreater(took, 2)
        self.assertLess(took, 12)


class RefreshRate(Folder):
    def ask(self, *replies):
        path = str(self.tmp / "X1")
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.bind(path)
        server.listen()
        requests = []

        def serve():
            with contextlib.suppress(OSError), server.accept()[0] as conn:
                for size, reply in zip((12, 16, 8), replies):
                    requests.append(conn.recv(size, socket.MSG_WAITALL))
                    conn.sendall(reply)
        thread = threading.Thread(target=serve)
        thread.start()
        rate = gvisor["refresh_rate"](path)
        thread.join(10)
        return rate, requests

    # Three bytes of vendor name, padded, one format of 8 bytes, then the root.
    SETUP = struct.pack("<16xH3xB10x", 3, 1) + b"abc\0" + b"\0" * 8 + struct.pack("<I36x", 0x123)
    ACCEPTED = struct.pack("<BxHHH", 1, 11, 0, len(SETUP) // 4) + SETUP
    RANDR = struct.pack("<B7xBB22x", 1, 1, 140)

    def test_the_rate_is_read(self):
        self.assertEqual(len(self.SETUP) % 4, 0)
        rate, requests = self.ask(self.ACCEPTED, self.RANDR, struct.pack("<B25xH4x", 1, 144))
        self.assertEqual(rate, 144)
        self.assertEqual(requests[2], struct.pack("<BBHI", 140, 5, 2, 0x123))

    def test_a_server_without_one(self):
        for replies in ((b"\0" * 8,), (self.ACCEPTED, struct.pack("<B31x", 1)),
                        (self.ACCEPTED, self.RANDR, struct.pack("<B31x", 0)), (self.ACCEPTED, b"")):
            with self.subTest(replies=len(replies)):
                (self.tmp / "X1").unlink(missing_ok=True)
                self.assertEqual(self.ask(*replies)[0], 0)
        self.assertEqual(gvisor["refresh_rate"](str(self.tmp / "none")), 0)


def pid_namespace():
    """bwrap's options for a pid namespace with its own /proc, where possible."""
    bwrap = shutil.which("bwrap")
    options = [bwrap, "--unshare-user", "--uid", "0", "--gid", "0", "--unshare-pid", "--dev-bind", "/", "/",
               "--proc", "/proc", "--cap-add", "ALL"]
    if bwrap and subprocess.run([*options, "true"], capture_output=True).returncode == 0:
        return options
    return None


class Guest(unittest.TestCase):
    """The first process inside gVisor. It signals all others, so never here."""
    def start(self, *command, uid=1234):
        options = pid_namespace()
        if not options:
            self.skipTest("bwrap cannot mount /proc here")
        process = subprocess.Popen(
            [*options, sys.executable, "-I", str(HELPER), "--guest", str(uid), "1235", "--", *command],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def test_the_game_gets_the_id_and_no_capabilities_or_input(self):
        process = self.start("sh", "-c", "id -u; id -g; grep CapEff /proc/self/status; "
                                         "readlink /proc/self/fd/0; exit 9")
        self.assertEqual(process.stdout.read().split(),
                         ["1234", "1235", "CapEff:", "0" * 16, "/dev/null"])
        self.assertEqual(process.wait(10), 9)

    def test_closing_the_input_ends_the_game(self):
        process = self.start("sh", "-c", 'trap "echo saved; exit 4" TERM; echo ready; while :; do sleep .1; done')
        self.assertEqual(process.stdout.readline(), "ready\n")
        process.stdin.close()
        self.assertEqual(process.stdout.read(), "saved\n")
        self.assertEqual(process.wait(10), 4)
        process.stdin = None

    def test_how_the_game_ended_is_passed_on(self):
        self.assertEqual(self.start("sh", "-c", "kill -SEGV $$").wait(10), 128 + signal.SIGSEGV)
        process = self.start("/nonexistent/game")
        self.assertEqual(process.wait(10), 127)
        self.assertIn("/nonexistent/game: No such file", process.stderr.read())


# Stands in for libwayland-client and prints the requests it is asked to send;
# main() makes those Xwayland makes.
WAYLAND = r"""
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
struct message { const char *name, *signature; const void **types; };
struct interface {
    const char *name; int version, methods_n; const struct message *methods;
    int events_n; const struct message *events;
};
union arg { int32_t i; uint32_t u; void *o; };
struct proxy { const struct interface *interface; int id; void (**listener)(void *, struct proxy *); void *data; };
static const struct message surface_m[] = {{"destroy", ""}, {"attach", "?oii"}, {"damage", "iiii"}},
    pool_m[] = {{"create_buffer", "niiiiu"}, {"destroy", ""}, {"resize", "i"}}, buffer_m[] = {{"destroy", ""}};
static const struct interface surface_i = {"wl_surface", 6, 3, surface_m, 0, 0},
    pool_i = {"wl_shm_pool", 1, 3, pool_m, 0, 0}, buffer_i = {"wl_buffer", 1, 1, buffer_m, 0, 0};
static struct proxy *made[99];
static int count;
static struct proxy *make(const struct interface *interface)
{
    struct proxy *p = calloc(1, sizeof(*p));
    p->interface = interface; p->id = ++count;
    return made[p->id] = p;
}
struct proxy *wl_proxy_marshal_array_flags(struct proxy *p, uint32_t opcode,
    const struct interface *interface, uint32_t version, uint32_t flags, union arg *args)
{
    const struct message *m = &p->interface->methods[opcode];
    struct proxy *new = interface ? make(interface) : NULL;
    int n = 0;
    printf("%d.%s", p->id, m->name);
    for (const char *s = m->signature; *s; s++) {
        if (*s == '?') continue;
        if (*s == 'n') printf(" new=%d", new->id);
        else if (*s == 'o') printf(" %d", args[n].o ? ((struct proxy *)args[n].o)->id : 0);
        else printf(" %d", args[n].i);
        n++;
    }
    puts(flags & 1 ? " gone" : "");
    (void)version;
    return new;
}
int wl_proxy_add_listener(struct proxy *p, void (**listener)(void *, struct proxy *), void *data)
{ p->listener = listener; p->data = data; return 0; }
const void *wl_proxy_get_listener(struct proxy *p) { return p->listener; }
void *wl_proxy_get_user_data(struct proxy *p) { return p->data; }
uint32_t wl_proxy_get_version(struct proxy *p) { return p->interface->version; }
struct proxy *wl_proxy_marshal_flags(struct proxy *, uint32_t, const struct interface *, uint32_t, uint32_t, ...);

static void released(void *data, struct proxy *p) { printf("%s %d released\n", (char *)data, p->id); }
static void (*listener[])(void *, struct proxy *) = { released };
static void release(int id) { printf("- release %d\n", id); made[id]->listener[0](made[id]->data, made[id]); }
static void attach(struct proxy *surface, struct proxy *buffer)
{ wl_proxy_marshal_flags(surface, 1, NULL, 6, 0, buffer, 0, 0); }

int main(void)
{
    struct proxy *surface = make(&surface_i), *pool = make(&pool_i), *other = make(&buffer_i);
    struct proxy *buffer = wl_proxy_marshal_flags(pool, 0, &buffer_i, 1, 0, NULL, 0, 640, 480, 2560, 1u);
    wl_proxy_marshal_flags(pool, 1, NULL, 1, 1);
    wl_proxy_add_listener(buffer, listener, "buffer");
    attach(surface, buffer);
    wl_proxy_marshal_flags(surface, 2, NULL, 6, 0, 1, 2, 3, 4);
    release(5);
    attach(surface, buffer);
    attach(surface, buffer);
    release(6);
    release(7);
    attach(surface, NULL);
    attach(surface, other);
    attach(surface, buffer);
    wl_proxy_marshal_flags(buffer, 0, NULL, 1, 1);
    return 0;
}
"""


@unittest.skipUnless(shutil.which("cc"), "needs a C compiler")
class FreshBuffers(Folder):
    def test_each_attach_gets_a_buffer_of_its_own(self):
        library, program = self.tmp / "fresh.so", self.tmp / "client"
        subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared", "-o", library,
                        GVISOR / "xwayland-fresh-buffers.c"], check=True, timeout=60)
        subprocess.run(["cc", "-rdynamic", "-o", program, "-xc", "-", "-xnone", library], input=WAYLAND,
                       text=True, check=True, timeout=60)
        out = subprocess.run([program], text=True, capture_output=True, timeout=10)
        self.assertEqual((out.returncode, out.stderr), (0, ""))
        # 1 is the window, 2 the pool, 3 a buffer from elsewhere, 4 Xwayland's.
        self.assertEqual(out.stdout.splitlines(), [
            "2.create_buffer new=4 0 640 480 2560 1",
            # The pool stays for as long as the buffer does.
            "2.create_buffer new=5 0 640 480 2560 1", "1.attach 5 0 0",
            "1.damage 1 2 3 4",
            "- release 5", "5.destroy gone", "buffer 4 released",
            "2.create_buffer new=6 0 640 480 2560 1", "1.attach 6 0 0",
            "2.create_buffer new=7 0 640 480 2560 1", "1.attach 7 0 0",
            # In use until gamescope has given back both.
            "- release 6", "6.destroy gone",
            "- release 7", "7.destroy gone", "buffer 4 released",
            "1.attach 0 0 0", "1.attach 3 0 0",
            "2.create_buffer new=8 0 640 480 2560 1", "1.attach 8 0 0",
            "8.destroy gone", "2.destroy gone", "4.destroy gone"])


if __name__ == "__main__":
    unittest.main()
