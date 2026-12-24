#!/usr/bin/env python3
"""sandbox-get-runtime against a local download site serving made-up Godot
export templates and Ren'Py SDKs, honest and otherwise.

Run: python3 -m unittest tests.test_get_runtime -v
"""
import bz2
import contextlib
import hashlib
import http.server
import importlib.machinery
import importlib.util
import io
import os
import re
import resource
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_scripts_and_completions import godot_pack  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from paths import repo_path
ARCH = os.uname().machine
# Made-up signing keys standing in for Ren'Py's release key ("renpy") and
# someone else's ("other"): uid -> armored public key file. setUpModule.
KEYS = {}
GNUPG = None
# Made-up OpenSSL keys standing in for kirikiri-native's release keys:
# (who, alg) -> (private_key_path, public_key_path). setUpModule.
KIRI_KEYS = {}
KIRI_DIR = None


def gpg(*args, **kwargs):
    return subprocess.run(["gpg", "--batch", "--quiet", "--homedir", GNUPG, *args],
                          check=True, capture_output=True, **kwargs).stdout


def sign_kirikiri(data, alg, who="kirikiri"):
    """Sign DATA with OpenSSL pkeyutl -rawin as kirikiri-native's workflow does."""
    key_path, _ = KIRI_KEYS[(who, alg)]
    with tempfile.TemporaryDirectory(prefix="sgr-sign-") as d:
        msg = Path(d) / "msg"
        sig = Path(d) / "sig"
        msg.write_bytes(data)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", str(key_path),
                        "-rawin", "-in", str(msg), "-out", str(sig)],
                       check=True, capture_output=True)
        return sig.read_bytes()


def setUpModule():
    global GNUPG, KIRI_DIR
    if not shutil.which("gpg") or not (shutil.which("gpgv") or shutil.which("gpgv2")):
        raise unittest.SkipTest("needs gpg and gpgv")
    if not shutil.which("openssl"):
        raise unittest.SkipTest("needs openssl")
    if subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/", "/", "true"],
                      capture_output=True).returncode if shutil.which("bwrap") else True:
        raise unittest.SkipTest("needs a working bubblewrap")
    GNUPG = tempfile.mkdtemp(prefix="sgr-gpg-")
    for uid in ("renpy", "other"):
        gpg("--passphrase", "", "--quick-gen-key", f"{uid}@test.invalid", "ed25519", "sign", "never")
        KEYS[uid] = Path(GNUPG) / f"{uid}.asc"
        KEYS[uid].write_bytes(gpg("--armor", "--export", f"{uid}@test.invalid"))
    KIRI_DIR = tempfile.mkdtemp(prefix="sgr-kiri-")
    for who in ("kirikiri", "other"):
        for alg in ("ML-DSA-87", "ED448"):
            priv = Path(KIRI_DIR) / f"{who}-{alg}.key"
            pub = Path(KIRI_DIR) / f"{who}-{alg}.pub"
            subprocess.run(["openssl", "genpkey", "-algorithm", alg, "-out", str(priv)],
                           check=True, capture_output=True)
            subprocess.run(["openssl", "pkey", "-in", str(priv), "-pubout", "-out", str(pub)],
                           check=True, capture_output=True)
            KIRI_KEYS[(who, alg)] = (priv, pub)


def tearDownModule():
    if GNUPG:
        subprocess.run(["gpgconf", "--homedir", GNUPG, "--kill", "all"], capture_output=True)
        shutil.rmtree(GNUPG, ignore_errors=True)
    if KIRI_DIR:
        shutil.rmtree(KIRI_DIR, ignore_errors=True)


def signed(text, key="renpy"):
    """TEXT clearsigned as renpy.org signs its checksums.txt."""
    return gpg("--local-user", f"{key}@test.invalid", "--clearsign",
               input=text.encode()).decode()


class Site(http.server.ThreadingHTTPServer):
    """FILES maps a path to bytes; RANGES says whether byte ranges are
    served. REQUESTS records (path, Range header) per request; REDIRECTS
    maps a path to the Location a 302 sends it to."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.files, self.ranges, self.requests, self.redirects = {}, True, [], {}
        # Paths answered as a file of zeros with TAIL at its end, without
        # making the bytes in memory: (size, tail).
        self.generated = {}
        # How ranges are answered: None as asked; "short" with at most 100
        # bytes (allowed); "extra" with bytes past the range sent too;
        # "longer" claiming a longer range than was asked.
        self.range_mode = None
        # True: every answer is chunked and ends in the middle of a chunk.
        self.cut_off = False
        # Paths whose answer waits until RELEASE is set; STALLED says one is
        # waiting.
        self.stall = set()
        self.stalled = threading.Event()
        self.release = threading.Event()

    def handle_error(self, request, client_address):
        # A client that read what it needed and hung up is no error.
        if not isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            super().handle_error(request, client_address)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        site = self.server
        rng = self.headers.get("Range")
        site.requests.append((self.path, rng))
        if self.path in site.stall:
            site.stalled.set()
            site.release.wait(30)
            return
        if self.path in site.redirects:
            self.send_response(302)
            self.send_header("Location", site.redirects[self.path])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path in site.generated:
            size, tail = site.generated[self.path]
            match = re.fullmatch(r"bytes=(\d+)-(\d+)", rng or "")
            if not match or not site.ranges:
                self.send_error(416)
                return
            start, end = int(match.group(1)), min(int(match.group(2)), size - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(end - start + 1))
            self.end_headers()
            tail_start = size - len(tail)
            while start <= end:
                if start >= tail_start:
                    piece = tail[start - tail_start:end - tail_start + 1]
                else:
                    piece = bytes(min(end, tail_start - 1) - start + 1)
                    if len(piece) > 1 << 20:
                        piece = bytes(1 << 20)
                self.wfile.write(piece)
                start += len(piece)
            return
        if self.path.endswith("/") and self.path not in site.files:
            names = sorted({p[len(self.path):].split("/", 1)[0] + "/"
                            for p in site.files if p.startswith(self.path)
                            and "/" in p[len(self.path):]})
            body = "".join(f'<a href="{n}">{n}</a>\n' for n in names).encode()
        else:
            body = site.files.get(self.path)
        if body is None:
            self.send_error(404)
            return
        if self.server.cut_off:
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"1000\r\n" + body[:10])
            return
        match = re.fullmatch(r"bytes=(\d+)-(\d+)", rng or "")
        if match and site.ranges:
            start, end = int(match.group(1)), min(int(match.group(2)), len(body) - 1)
            if site.range_mode == "short":
                end = min(end, start + 99)
            elif site.range_mode == "longer":
                end = len(body) - 1
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(body)}")
            body = body[start:end + 1] + (bytes(1 << 20) if site.range_mode == "extra" else b"")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def templates_zip(version_txt, runtimes=None, padding=3 << 20):
    """An export templates .tpz: version.txt, the Linux runtimes and a large
    member that a ranged download must never fetch."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("templates/windows_release_x86_64.exe", os.urandom(padding))
        for name in runtimes if runtimes is not None else (
                "linux_release.x86_64", "linux_release.arm64",
                "linux_x11_64_release", "linux_x11_arm64_release"):
            z.writestr(f"templates/{name}", b"\x7fELF runtime " + name.encode())
        z.writestr("templates/version.txt", version_txt)
    return out.getvalue()


def sdk_tar(top, version, extra=()):
    """A Ren'Py SDK .tar.bz2 whose top folder is TOP; EXTRA are TarInfo,
    bytes pairs appended after it."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:bz2") as tar:
        def add(name, data=b"", mode=0o644, kind=tarfile.REGTYPE, link=""):
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.linkname = kind, mode, link
            info.size = len(data) if kind == tarfile.REGTYPE else 0
            tar.addfile(info, io.BytesIO(data) if kind == tarfile.REGTYPE else None)
        add(top, kind=tarfile.DIRTYPE, mode=0o755)
        add(f"{top}/renpy.sh", b"#!/bin/sh\n", 0o4755)
        add(f"{top}/renpy", kind=tarfile.DIRTYPE, mode=0o755)
        add(f"{top}/renpy/vc_version.py", f"version = '{version}'\n".encode())
        add(f"{top}/lib", kind=tarfile.DIRTYPE, mode=0o755)
        add(f"{top}/lib/py3-linux-{ARCH}", kind=tarfile.DIRTYPE, mode=0o755)
        add(f"{top}/lib/py3-linux-{ARCH}/renpy", b"\x7fELF", 0o775)
        add(f"{top}/lib/python", kind=tarfile.SYMTYPE, link=f"py3-linux-{ARCH}")
        for args in extra:
            add(**args)
    return out.getvalue()


def pax_archive(value_size=200 << 20):
    """A tiny .tar.bz2 whose pax header decompresses to VALUE_SIZE bytes."""
    body_size = len(b"comment=") + value_size + 1
    length = body_size + 2
    while True:
        longer = body_size + len(str(length)) + 1
        if longer == length:
            break
        length = longer
    info = tarfile.TarInfo("././@PaxHeader")
    info.type, info.size, info.mode = tarfile.XHDTYPE, length, 0o644
    header = info.tobuf(format=tarfile.USTAR_FORMAT)
    compressor = bz2.BZ2Compressor(1)
    out = bytearray(compressor.compress(header + f"{length} ".encode() + b"comment="))
    block = b"a" * (1 << 20)
    remaining = value_size
    while remaining:
        piece = block[:min(remaining, len(block))]
        out += compressor.compress(piece)
        remaining -= len(piece)
    out += compressor.compress(b"\n" + b"\0" * 1024)
    out += compressor.flush()
    return bytes(out)


def global_pax_archive(count=350, value_size=900 << 10):
    """A tiny .tar.bz2 of COUNT global pax headers under MAX_TAR_READ each,
    whose combined keys would exhaust memory if accumulated."""
    compressor = bz2.BZ2Compressor(1)
    out = bytearray()
    value = b"a" * value_size
    for index in range(count):
        record = f"k{index}=".encode() + value + b"\n"
        length = len(record) + 1
        while True:
            entry = f"{length} ".encode() + record
            if len(entry) == length:
                break
            length = len(entry)
        info = tarfile.TarInfo(f"././@PaxHeader.{index}")
        info.type, info.size, info.mode = tarfile.XGLTYPE, len(entry), 0o644
        out += compressor.compress(info.tobuf(format=tarfile.USTAR_FORMAT) + entry
                                   + b"\0" * ((-len(entry)) % tarfile.BLOCKSIZE))
    info = tarfile.TarInfo("renpy-8.3.7-sdk")
    info.type, info.mode = tarfile.DIRTYPE, 0o755
    out += compressor.compress(info.tobuf(format=tarfile.USTAR_FORMAT) + b"\0" * 1024)
    out += compressor.flush()
    return bytes(out)


def patched(data, signature, offset, new):
    """DATA with the bytes NEW written OFFSET bytes after every SIGNATURE."""
    out = bytearray(data)
    for found in re.finditer(re.escape(signature), data):
        out[found.start() + offset:found.start() + offset + len(new)] = new
    return bytes(out)


def checksums(name, data, key="renpy"):
    text = (f"# md5\n{hashlib.md5(data).hexdigest()} {name}\n\n"
            f"# sha256\n{hashlib.sha256(data).hexdigest()} {name}\n")
    return signed(text, key) if key else text


class GetRuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="sandbox-get-runtime-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.home = self.base / "home"
        self.data = self.home / ".local" / "share"
        self.data.mkdir(parents=True)
        self.site = Site()
        threading.Thread(target=self.site.serve_forever, daemon=True).start()
        self.addCleanup(self.site.server_close)
        self.addCleanup(self.site.shutdown)
        self.addCleanup(self.site.release.set)
        url = f"http://127.0.0.1:{self.site.server_address[1]}"
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home),
                    "SANDBOX_GODOT_DOWNLOADS": f"{url}/godot",
                    "SANDBOX_RENPY_DOWNLOADS": f"{url}/renpy",
                    "SANDBOX_KIRIKIRI_RELEASES": f"{url}/kiri",
                    "SANDBOX_KIRIKIRI_MLDSA87_KEY": str(KIRI_KEYS[("kirikiri", "ML-DSA-87")][1]),
                    "SANDBOX_KIRIKIRI_ED448_KEY": str(KIRI_KEYS[("kirikiri", "ED448")][1]),
                    "SANDBOX_RENPY_KEY": str(KEYS["renpy"]),
                    "SANDBOX_GODOT_PACK": str(repo_path("sandbox-godot-pack"))}

    @staticmethod
    def landlock():
        """Whether this kernel has Landlock."""
        abi = subprocess.run([sys.executable, "-I", str(repo_path("sandbox-landlock")), "--abi"],
                             capture_output=True, text=True).stdout
        return int(abi) > 0

    def run_tool(self, *args, tool=None):
        return subprocess.run([sys.executable, "-I", str(tool or repo_path("sandbox-get-runtime")), *args],
                              env=self.env, capture_output=True, text=True, timeout=60)

    def tool_unpacking_with(self, code, task='renpy(name, source="/archive", out="/out")'):
        """A copy of the tool whose confined unpacker is CODE, the body of
        unpack_TASK: the checks it makes are gone, and only the confinement
        and the parent's own checks are left."""
        folder = self.base / "altered"
        folder.mkdir(exist_ok=True)
        text = repo_path("sandbox-get-runtime").read_text()
        marker = "# What unpack_confined can run"
        self.assertEqual(text.count(marker), 1)
        body = "".join(f"    {line}\n" for line in code.strip().splitlines())
        tool = folder / "sandbox-get-runtime"
        tool.write_text(text.replace(
            marker, f"def unpack_{task}:\n{body}\n\n{marker}"))
        for name in ("sandbox-landlock", "sandbox-seccomp", "sandbox-game-lib"):
            if not (folder / name).exists():
                (folder / name).symlink_to(repo_path(name))
        return tool

    GODOT_TASK = 'godot(size, name, runtime, out="/out")'

    def script(self, name, text):
        """An executable TEXT in a folder of its own, to stand in for NAME."""
        folder = self.base / "stand-ins"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def path_without(self, *names):
        """A PATH folder with every system program but NAMES."""
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        for folder in ("/bin", "/usr/bin"):
            for entry in os.listdir(folder):
                # lexists: a link there may lead nowhere.
                if not entry.startswith(names) and not os.path.lexists(bin_dir / entry):
                    (bin_dir / entry).symlink_to(Path(folder) / entry)
        return bin_dir

    def run_tool_limited(self, *args, memory=256 << 20, timeout=60):
        def limit():
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        return subprocess.run([sys.executable, "-I", str(repo_path("sandbox-get-runtime")), *args],
                              env=self.env, capture_output=True, text=True, timeout=timeout,
                              preexec_fn=limit)

    def lib(self, script, *args):
        return subprocess.run(["bash", "-c", f'. "$1"; shift; {script}', "bash",
                               str(repo_path("sandbox-game-lib")), *args],
                              env=self.env, capture_output=True, text=True).stdout.strip()

    def load_tool(self, path=None):
        loader = importlib.machinery.SourceFileLoader(
            "sandbox_get_runtime", str(path or repo_path("sandbox-get-runtime")))
        tool = importlib.util.module_from_spec(
            importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(tool)
        return tool

    def serve_godot(self, tag, data):
        name = f"Godot_v{tag}_export_templates.tpz"
        self.site.files[f"/godot/{tag}/{name}"] = data

    def serve_renpy(self, folder, data, sums=True, flavour="sdk", key="renpy"):
        name = f"renpy-{folder}-{flavour}.tar.bz2"
        self.site.files[f"/renpy/{folder}/{name}"] = data
        if sums:
            self.site.files[f"/renpy/{folder}/checksums.txt"] = \
                checksums(name, data, key).encode()

    # ---- Godot --------------------------------------------------------------

    def test_godot_runtime_is_read_out_of_the_templates_by_range(self):
        data = templates_zip("4.2.2.stable")
        self.serve_godot("4.2.2-stable", data)
        result = self.run_tool("godot", "4.2.2")
        self.assertEqual(result.returncode, 0, result.stderr)
        folder = self.data / "godot-4.2.2-stable-runtime"
        runtime = folder / ("linux_release.arm64" if ARCH in ("aarch64", "arm64")
                            else "linux_release.x86_64")
        self.assertTrue(runtime.read_bytes().startswith(b"\x7fELF"))
        self.assertEqual(runtime.stat().st_mode & 0o777, 0o755)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), sorted([runtime.name, "version.txt"]))
        self.assertEqual([p.name for p in self.data.iterdir()], [folder.name])
        # sandbox-game finds it for a game of that version.
        self.assertEqual(self.lib('find_godot_runtime "$1"', "4.2.2"), str(runtime))
        # Every request was a range, and the padding was never fetched whole.
        fetched = 0
        for path, rng in self.site.requests:
            self.assertIsNotNone(rng, path)
            start, end = map(int, rng.removeprefix("bytes=").split("-"))
            fetched += min(end, len(data) - 1) - start + 1
        self.assertLess(fetched, len(data))
        # Again: nothing to do.
        self.site.requests.clear()
        result = self.run_tool("godot", "4.2.2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already installed", result.stdout)
        self.assertEqual(self.site.requests, [])

    def test_godot_versions_name_the_release_and_3x_runtime(self):
        self.serve_godot("3.6-stable", templates_zip("3.6.stable"))
        self.serve_godot("4.5-rc2", templates_zip("4.5.rc2"))
        self.assertEqual(self.run_tool("godot", "3.6.0").returncode, 0)
        name = "linux_x11_arm64_release" if ARCH in ("aarch64", "arm64") else "linux_x11_64_release"
        self.assertTrue((self.data / "godot-3.6-stable-runtime" / name).is_file())
        self.assertEqual(self.run_tool("godot", "4.5-rc2").returncode, 0)
        self.assertTrue((self.data / "godot-4.5-rc2-runtime" / "version.txt").is_file())
        for bad in ("4", "4.x", "../4.3", "4.3-stable/../x"):
            with self.subTest(bad):
                result = self.run_tool("godot", bad)
                self.assertEqual(result.returncode, 1)
                self.assertIn("not a Godot version", result.stderr)

    def test_godot_status_of_an_installed_runtime_must_match_the_one_asked_for(self):
        self.serve_godot("4.5-rc2", templates_zip("4.5.rc2"))
        self.serve_godot("4.5-stable", templates_zip("4.5.stable"))
        self.assertEqual(self.run_tool("godot", "4.5-rc2").returncode, 0)
        result = self.run_tool("godot", "4.5-rc2")
        self.assertIn("already installed", result.stdout)
        # The release candidate is no stand-in for the release.
        result = self.run_tool("godot", "4.5")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("already installed", result.stdout)
        self.assertTrue((self.data / "godot-4.5-stable-runtime" / "version.txt").is_file())
        self.assertTrue((self.data / "godot-4.5-rc2-runtime" / "version.txt").is_file())
        self.assertIn("already installed", self.run_tool("godot", "4.5").stdout)

    def test_godot_templates_that_do_not_fit_install_nothing(self):
        cases = [
            ("4.2.2", templates_zip("4.2.1.stable"), "holds Godot 4.2.1"),
            ("4.2.3", templates_zip("4.2.3.stable", runtimes=()), "has no templates/"),
            ("4.2.4", b"not a zip at all" * 100, "download failed"),
            ("4.2.5", None, "no Godot 4.2.5-stable export templates"),
        ]
        for version, data, message in cases:
            with self.subTest(version):
                if data is not None:
                    self.serve_godot(f"{version}-stable", data)
                result = self.run_tool("godot", version)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])

    def test_godot_without_byte_ranges_says_so(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        self.site.ranges = False
        result = self.run_tool("godot", "4.2.2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("not served in byte ranges", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_godot_ranges_are_read_as_asked_and_no_further(self):
        # A server may answer a range with less than asked: the rest is
        # asked for next. More than asked, or past the range it names, is
        # not what was asked for.
        data = templates_zip("4.2.2.stable", padding=64 << 10)
        self.serve_godot("4.2.2-stable", data)
        self.site.range_mode = "short"
        result = self.run_tool("godot", "4.2.2")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.data / "godot-4.2.2-stable-runtime" / "version.txt").is_file())
        for mode in ("extra", "longer"):
            with self.subTest(mode):
                shutil.rmtree(self.data / "godot-4.2.2-stable-runtime", ignore_errors=True)
                self.site.range_mode = mode
                result = self.run_tool("godot", "4.2.2")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("range", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])

    def test_godot_members_larger_than_a_runtime_are_refused(self):
        # The size the zip's directory gives is what extraction stops at.
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("templates/linux_release.x86_64", b"\x7fELF")
            z.writestr("templates/linux_release.arm64", b"\x7fELF")
            z.writestr("templates/version.txt", b"4.2.2.stable\n" + b" " * (8 << 10))
        self.serve_godot("4.2.2-stable", out.getvalue())
        result = self.run_tool("godot", "4.2.2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("larger than any Godot runtime", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_a_dangling_link_at_the_install_target_stops_before_downloading(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        target = self.data / "godot-4.2.2-stable-runtime"
        target.symlink_to(self.base / "missing")
        result = self.run_tool("godot", "4.2.2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("in the way", result.stderr)
        self.assertEqual(self.site.requests, [])
        self.assertTrue(target.is_symlink())

    def test_an_install_that_finishes_during_a_download_counts_as_installed(self):
        # Another process reaches the rename first: this one then finds the
        # runtime in place and reports it rather than failing.
        tool = self.load_tool()
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        target = self.data / "godot-4.2.2-stable-runtime"
        runtime = "linux_release.arm64" if ARCH in ("aarch64", "arm64") \
            else "linux_release.x86_64"
        original_staging = tool.staging

        def another_install(parent):
            # After this download saw no runtime at the target, but before it
            # renames its own there.
            target.mkdir()
            (target / "version.txt").write_text("4.2.2.stable\n")
            (target / runtime).write_bytes(b"\x7fELF")
            (target / runtime).chmod(0o755)
            return original_staging(parent)

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(tool, "staging", side_effect=another_install):
            tool.get_godot("4.2.2")
        self.assertEqual((target / "version.txt").read_text(), "4.2.2.stable\n")
        self.assertEqual(list(self.data.glob(".sandbox-get-runtime-*")), [])

    def test_sigterm_during_a_download_leaves_no_staging_folder(self):
        self.site.files["/renpy/8.3.7/checksums.txt"] = b"not a checksums file"
        self.site.stall.add("/renpy/8.3.7/checksums.txt")
        process = subprocess.Popen(
            [sys.executable, "-I", str(repo_path("sandbox-get-runtime")), "renpy", "8.3.7"],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(self.site.stalled.wait(30))
            self.assertEqual(len(list(self.data.glob(".sandbox-get-runtime-*"))), 1)
            process.terminate()
            self.assertNotEqual(process.wait(timeout=30), 0)
        finally:
            self.site.release.set()
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual(list(self.data.glob(".sandbox-get-runtime-*")), [])

    def test_a_second_sigterm_does_not_cut_the_staging_cleanup_short(self):
        self.site.files["/renpy/8.3.7/checksums.txt"] = b"not a checksums file"
        self.site.stall.add("/renpy/8.3.7/checksums.txt")
        process = subprocess.Popen(
            [sys.executable, "-I", str(repo_path("sandbox-get-runtime")), "renpy", "8.3.7"],
            env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            self.assertTrue(self.site.stalled.wait(30))
            stage = next(self.data.glob(".sandbox-get-runtime-*"))
            many = stage / "many"
            many.mkdir()
            for number in range(10_000):
                (many / str(number)).touch()
            process.terminate()
            time.sleep(0.01)
            self.assertIsNone(process.poll(), "the cleanup finished before the second signal")
            process.terminate()
            self.assertNotEqual(process.wait(timeout=30), 0)
        finally:
            self.site.release.set()
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual(list(self.data.glob(".sandbox-get-runtime-*")), [])

    def test_relative_xdg_data_home_is_used_as_sandbox_game_lib_does(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        env = dict(self.env, XDG_DATA_HOME="relative-data")
        result = subprocess.run(
            [sys.executable, "-I", str(repo_path("sandbox-get-runtime")), "godot", "4.2.2"],
            env=env, cwd=self.base, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.base / "relative-data" /
                         "godot-4.2.2-stable-runtime" / "version.txt").is_file())

    def test_redirects_lead_to_http_and_https_only_and_never_down(self):
        loader = importlib.machinery.SourceFileLoader("sandbox_get_runtime",
                                                      str(repo_path("sandbox-get-runtime")))
        tool = importlib.util.module_from_spec(
            importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(tool)
        handler = next(h for h in tool._opener().handlers
                       if isinstance(h, urllib.request.HTTPRedirectHandler))
        for old, new, allowed in [("HTTPS://a.test/x", "http://b.test/y", False),
                                  ("https://a.test/x", "HTTPS://b.test/y", True),
                                  ("http://a.test/x", "https://b.test/y", True),
                                  ("http://a.test/x", "file:///etc/passwd", False),
                                  ("http://a.test/x", "ftp://b.test/y", False),
                                  ("http://a.test/x", "data:,x", False)]:
            with self.subTest(f"{old} -> {new}"):
                redirect = lambda: handler.redirect_request(
                    urllib.request.Request(old), None, 302, "Found", {}, new)
                if allowed:
                    self.assertEqual(redirect().full_url, new)
                else:
                    self.assertRaises(urllib.error.HTTPError, redirect)
        # urllib itself refuses a redirect to file:, but follows one to ftp:.
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.site.redirects["/renpy/8.3.7/checksums.txt"] = "ftp://127.0.0.1:1/checksums.txt"
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("redirect to ftp: refused", result.stderr)
        # A local folder named as the mirror is read from no more.
        self.env["SANDBOX_RENPY_DOWNLOADS"] = (self.base / "mirror").as_uri()
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("only HTTP and HTTPS downloads are made", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_text_from_the_server_is_bounded(self):
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.site.files["/renpy/8.3.7/checksums.txt"] = b"#" * (5 << 20)
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1)
        self.assertIn("more than", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_an_oversized_zip_directory_is_refused_before_it_is_buffered(self):
        size = 300 << 20
        eocd = struct.pack(zipfile.structEndArchive, b"PK\x05\x06",
                           0, 0, 0, 0, size, 0, 0)
        name = "Godot_v4.2.2-stable_export_templates.tpz"
        self.site.generated[f"/godot/4.2.2-stable/{name}"] = (size + 100, eocd)
        result = self.run_tool_limited("godot", "4.2.2")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("single read", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_an_oversized_pax_header_is_refused_before_it_is_buffered(self):
        name = "renpy-8.3.7-sdk.tar.bz2"
        for label, data in (("single pax", pax_archive()),
                            ("many global pax", global_pax_archive())):
            with self.subTest(label):
                self.serve_renpy("8.3.7", data, sums=False)
                self.site.files["/renpy/8.3.7/checksums.txt"] = \
                    signed(f"# sha256\n{hashlib.sha256(data).hexdigest()} {name}\n").encode()
                result = self.run_tool_limited("renpy", "8.3.7")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("larger than any SDK", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])

    # ---- Ren'Py -------------------------------------------------------------

    def test_renpy_sdk_is_checked_and_unpacked(self):
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.24061811"))
        # A full build number finds its release's folder.
        result = self.run_tool("renpy", "8.3.7.24061811")
        self.assertEqual(result.returncode, 0, result.stderr)
        sdk = self.data / "renpy-8.3.7-sdk"
        self.assertEqual(self.lib('find_renpy_sdk "$1"', "8.3.7"), str(sdk))
        self.assertEqual(os.readlink(sdk / "lib" / "python"), f"py3-linux-{ARCH}")
        # No setuid and no group write survive.
        self.assertEqual((sdk / "renpy.sh").stat().st_mode & 0o7777, 0o755)
        self.assertEqual((sdk / "lib" / f"py3-linux-{ARCH}" / "renpy").stat().st_mode & 0o777, 0o755)
        self.assertEqual([p.name for p in self.data.iterdir()], [sdk.name])
        result = self.run_tool("renpy", "8.3.7")
        self.assertIn("already installed", result.stdout)

    def test_renpy_checksums_are_read_in_every_form_and_missing_ones_stop_it(self):
        data = sdk_tar("renpy-8.3.7-sdk", "8.3.7.1")
        name = "renpy-8.3.7-sdk.tar.bz2"
        digest = hashlib.sha256(data).hexdigest()
        # sha256sum's binary-mode *NAME, and the digest in capitals.
        self.serve_renpy("8.3.7", data, sums=False)
        self.site.files["/renpy/8.3.7/checksums.txt"] = \
            signed(f"# sha256\n{digest.upper()} *{name}\n").encode()
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("HTTPS alone", result.stderr)
        shutil.rmtree(self.data / "renpy-8.3.7-sdk")
        # Sums listed, none for this archive: not installed.
        self.site.files["/renpy/8.3.7/checksums.txt"] = \
            signed(f"# sha256\n{digest} renpy-8.3.7-sdkarm.tar.bz2\n").encode()
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1)
        self.assertIn("none for renpy-8.3.7-sdk.tar.bz2", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])
        # A signed file with no SHA-256 section is not a file to fall back on.
        self.site.files["/renpy/8.3.7/checksums.txt"] = \
            signed(f"# md5\n{hashlib.md5(data).hexdigest()} {name}\n").encode()
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1)
        self.assertIn("lists no SHA-256 sums", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_renpy_build_folders_are_found_from_the_index(self):
        # 6.99.14.3 is its own download folder; a game says 6.99.14. One
        # without signed sums is passed over: every release since 6.99.12
        # has them.
        self.serve_renpy("6.99.14.1", sdk_tar("renpy-6.99.14.1-sdk", "6.99.14.1"))
        self.serve_renpy("6.99.14.3", sdk_tar("renpy-6.99.14.3-sdk", "6.99.14.3"), sums=False)
        result = self.run_tool("renpy", "6.99.14")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.data / "renpy-6.99.14.1-sdk" / "renpy.sh").is_file())
        self.assertFalse((self.data / "renpy-6.99.14.3-sdk").exists())

    def test_renpy_releases_before_signing_take_unsigned_or_no_sums(self):
        self.serve_renpy("6.99.11", sdk_tar("renpy-6.99.11-sdk", "6.99.11.1"), key=None)
        result = self.run_tool("renpy", "6.99.11")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("HTTPS alone", result.stderr)
        self.serve_renpy("6.18.3", sdk_tar("renpy-6.18.3-sdk", "6.18.3.1"), sums=False)
        result = self.run_tool("renpy", "6.18.3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("publishes no SHA-256", result.stderr)

    def test_renpy_checksums_need_the_release_key_signature(self):
        data = sdk_tar("renpy-8.3.7-sdk", "8.3.7.1")
        name = "renpy-8.3.7-sdk.tar.bz2"
        honest = f"# sha256\n{hashlib.sha256(data).hexdigest()} {name}\n"
        stale = signed(f"# sha256\n{hashlib.sha256(b'old').hexdigest()} {name}\n")
        cases = [
            ("unsigned", honest, "is not signed, as every release's"),
            ("another key", signed(honest, "other"), "not signed with Ren'Py's release key"),
            ("altered", signed(honest).replace(name, name.replace("8.3.7", "8.3.8"), 1),
             "not signed with Ren'Py's release key"),
            # Only the signed text counts, not what is added around it.
            ("added after", stale + honest, "does not match the SHA-256"),
            ("missing", None, "no Ren'Py 8.3.7 SDK with its checksums.txt"),
        ]
        for label, sums, message in cases:
            with self.subTest(label):
                self.serve_renpy("8.3.7", data, sums=False)
                if sums is None:
                    self.site.files.pop("/renpy/8.3.7/checksums.txt", None)
                else:
                    self.site.files["/renpy/8.3.7/checksums.txt"] = sums.encode()
                result = self.run_tool("renpy", "8.3.7")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])

    def test_renpy_without_gpgv_downloads_nothing(self):
        self.env["PATH"] = str(self.path_without("gpgv"))
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("needs gpgv", result.stderr)
        self.assertFalse([path for path, _ in self.site.requests if path.endswith(".tar.bz2")])
        self.assertEqual(list(self.data.iterdir()), [])

    def test_renpy_release_key_is_shipped_and_used(self):
        # The key file beside the tool is Ren'Py's own; without
        # SANDBOX_RENPY_KEY it is the one checked against.
        tool = (repo_path("sandbox-get-runtime")).read_text()
        fingerprint = re.search(r'RENPY_KEY_FINGERPRINT = "([0-9A-F]{40})"', tool)[1]
        listed = gpg("--with-colons", "--show-keys", str(repo_path("renpy-release-key.asc"))).decode()
        self.assertEqual(re.findall(r"^fpr:+([0-9A-F]{40}):", listed, re.M)[0], fingerprint)
        del self.env["SANDBOX_RENPY_KEY"]
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("not signed with Ren'Py's release key", result.stderr)

    def test_renpy_archives_that_do_not_fit_install_nothing(self):
        good = sdk_tar("renpy-8.3.7-sdk", "8.3.7.1")
        outside = self.base / "outside"
        cases = [
            ("checksum", None, "does not match the SHA-256"),
            ("version", sdk_tar("renpy-8.3.7-sdk", "8.3.6.1"), "holds Ren'Py 8.3.6.1, not 8.3.7"),
            ("two tops", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1",
                                 [dict(name="other/file", data=b"x")]), "more than one top folder"),
            ("dot-dot", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1",
                                [dict(name="renpy-8.3.7-sdk/../../outside", data=b"x")]),
             "outside the SDK folder"),
            ("absolute link", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1",
                                      [dict(name="renpy-8.3.7-sdk/out", kind=tarfile.SYMTYPE,
                                            link=str(outside))]), "link out of the SDK folder"),
            ("link then through it", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/up", kind=tarfile.SYMTYPE, link="../../../.."),
            ]), "link out of the SDK folder"),
            ("hard link outside", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/out", kind=tarfile.LNKTYPE,
                     link="../../outside"),
            ]), "link out of the SDK folder"),
            # Without tarfile's data filter, a link replaced by a second
            # one under the same name was checked from where the first led.
            ("link replaced", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/lib/leak", kind=tarfile.SYMTYPE,
                     link="a/b/c/d/e/f/g/h/i/j"),
                dict(name="renpy-8.3.7-sdk/lib/leak", kind=tarfile.SYMTYPE,
                     link="../../../../../../../../outside"),
            ]), "entry twice"),
            ("folder through a link, link replaced", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/deep", kind=tarfile.DIRTYPE, mode=0o755),
                dict(name="renpy-8.3.7-sdk/via", kind=tarfile.SYMTYPE, link="deep"),
                dict(name="renpy-8.3.7-sdk/via/sub", kind=tarfile.DIRTYPE, mode=0o700),
                dict(name="renpy-8.3.7-sdk/./via", kind=tarfile.SYMTYPE, link="../../outside"),
            ]), "entry twice"),
            ("link above the SDK", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/escape", kind=tarfile.SYMTYPE, link=".."),
            ]), "link out of the SDK folder"),
            ("top is a link", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/x", kind=tarfile.SYMTYPE, link="."),
                dict(name="renpy-8.3.7-sdk/x/renpy.sh", data=b"again"),
            ]), "in the place of another"),
            ("sparse", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
                dict(name="renpy-8.3.7-sdk/hole", kind=tarfile.GNUTYPE_SPARSE),
            ]), "unexpected kind of entry"),
            ("device", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1",
                               [dict(name="renpy-8.3.7-sdk/dev", kind=tarfile.CHRTYPE)]),
             "unexpected kind of entry"),
            ("no linux runtime", None, "no Ren'Py SDK with a Linux runtime"),
        ]
        for label, data, message in cases:
            with self.subTest(label):
                if label == "checksum":
                    self.serve_renpy("8.3.7", good)
                    self.site.files["/renpy/8.3.7/checksums.txt"] = checksums(
                        "renpy-8.3.7-sdk.tar.bz2", b"something else").encode()
                elif label == "no linux runtime":
                    out = io.BytesIO()
                    with tarfile.open(fileobj=out, mode="w:bz2") as tar:
                        info = tarfile.TarInfo("renpy-8.3.7-sdk/renpy.sh")
                        tar.addfile(info, io.BytesIO(b""))
                    self.serve_renpy("8.3.7", out.getvalue())
                else:
                    self.serve_renpy("8.3.7", data)
                result = self.run_tool("renpy", "8.3.7")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])
                self.assertFalse(outside.exists())

    def test_renpy_hard_links_inside_the_sdk_are_unpacked(self):
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
            dict(name="renpy-8.3.7-sdk/shared", data=b"shared contents"),
            dict(name="renpy-8.3.7-sdk/copied", kind=tarfile.LNKTYPE,
                 link="renpy-8.3.7-sdk/shared"),
        ]))
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 0, result.stderr)
        sdk = self.data / "renpy-8.3.7-sdk"
        self.assertEqual((sdk / "shared").read_bytes(), b"shared contents")
        self.assertEqual((sdk / "copied").read_bytes(), b"shared contents")
        self.assertEqual((sdk / "shared").stat().st_ino,
                         (sdk / "copied").stat().st_ino)

    def test_renpy_archives_with_escaping_links_install_nothing(self):
        top = "renpy-8.3.7-sdk"
        runtime = f"{top}/lib/py3-linux-{ARCH}"
        deep = "a/b/c/d/e/f/g/h"
        # The first link resolves inside the SDK until the second makes its
        # first part a link, and the hard link points at a link rather than
        # a regular file.
        forward = sdk_tar(top, "8.3.7.1", [
            dict(name=f"{runtime}/leak", kind=tarfile.SYMTYPE,
                 link=f"{deep}/{'../' * 10}etc/passwd"),
            dict(name=f"{runtime}/a", kind=tarfile.SYMTYPE, link="."),
        ])
        folders = []
        for depth in range(1, 11):
            folders.append(dict(name=f"{top}/" + "/".join(f"d{i}" for i in range(1, depth + 1)),
                                kind=tarfile.DIRTYPE, mode=0o755))
        hard = sdk_tar(top, "8.3.7.1", folders + [
            dict(name=f"{top}/d1/d2/d3/d4/d5/d6/d7/d8/d9/d10/deep_sym",
                 kind=tarfile.SYMTYPE, link=f"{'../' * 10}etc/passwd"),
            dict(name=f"{runtime}/leak", kind=tarfile.LNKTYPE,
                 link=f"{top}/d1/d2/d3/d4/d5/d6/d7/d8/d9/d10/deep_sym"),
        ])
        for label, data in (("forward", forward), ("hard link", hard)):
            with self.subTest(label):
                self.serve_renpy("8.3.7", data)
                result = self.run_tool("renpy", "8.3.7")
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("link out of the SDK folder", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])
            # The unpacker's own checks, where tarfile has no data filter.
            with self.subTest(label, hidden=True):
                tool = self.load_tool()
                archive = self.base / "sdk.tar.bz2"
                archive.write_bytes(data)
                out = Path(tempfile.mkdtemp(dir=self.base))
                with mock.patch.object(tarfile, "data_filter", create=True):
                    del tarfile.data_filter
                    with self.assertRaisesRegex(tool.Failure, "link out of the SDK folder"):
                        tool.unpack_renpy("sdk", archive, out)

    # ---- the confinement ----------------------------------------------------

    def test_archives_cannot_write_outside_even_without_the_checks(self):
        tool = self.tool_unpacking_with("""
extra = {"filter": "fully_trusted"} if hasattr(tarfile, "data_filter") else {}
with tarfile.open(source) as archive:
    archive.extractall(out, **extra)
""")
        top = "renpy-8.3.7-sdk"
        outside = self.base / "outside"
        loose = self.load_tool(tool)
        for label, extra in (
                ("absolute path", [dict(name=str(outside), data=b"x")]),
                ("dot-dot", [dict(name="../" * 40 + str(outside)[1:], data=b"x")]),
                ("through a link", [dict(name=f"{top}/up", kind=tarfile.SYMTYPE, link=str(self.base)),
                                    dict(name=f"{top}/up/outside", data=b"x")])):
            with self.subTest(label):
                data = sdk_tar(top, "8.3.7.1", extra)
                # This archive does get out of an unpacker that nothing holds.
                archive = self.base / "sdk.tar.bz2"
                archive.write_bytes(data)
                loose.unpack_renpy("sdk", archive, tempfile.mkdtemp(dir=self.base))
                self.assertTrue(outside.exists())
                outside.unlink()
                self.serve_renpy("8.3.7", data)
                result = self.run_tool("renpy", "8.3.7", tool=tool)
                self.assertEqual(result.returncode, 1, result.stdout)
                # It ran, and the system refused it or had no such folder.
                self.assertRegex(result.stderr, r"^sandbox-get-runtime: download failed: \[Errno \d+\]")
                self.assertFalse(outside.exists())
                self.assertEqual(list(self.data.iterdir()), [])

    def test_an_unpacker_that_was_taken_over_reaches_nothing(self):
        (self.home / "secret").write_text("secret")
        port = self.site.server_address[1]
        tool = self.tool_unpacking_with(f"""
import ctypes, socket
def attempt(what, action):
    try:
        action()
    except OSError:
        return
    got.append(what)
got = []
attempt("read home", lambda: open({str(self.home / "secret")!r}).read())
attempt("write home", lambda: open({str(self.home / "planted")!r}, "w"))
attempt("write root", lambda: open("/planted", "w"))
attempt("write archive", lambda: open(source, "ab"))
attempt("network", lambda: socket.create_connection(("127.0.0.1", {port}), 5))
if {self.landlock()}:
    attempt("past landlock", lambda: open("/landlock").read())
if ctypes.CDLL(None).unshare(0x10000000) == 0:
    got.append("user namespace")
if any(key.startswith("SANDBOX_") or key == "HOME" for key in os.environ):
    got.append("environment")
open(out + "/allowed", "w").close()
raise Failure("reached: " + repr(got))
""")
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.site.requests.clear()
        result = self.run_tool("renpy", "8.3.7", tool=tool)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stderr, "sandbox-get-runtime: reached: []\n")
        self.assertFalse((self.home / "planted").exists())
        self.assertEqual(list(self.data.iterdir()), [])

    def test_what_an_unpacker_that_was_taken_over_leaves_is_refused(self):
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        good = """
import subprocess
with tarfile.open(source) as archive:
    archive.extractall(out, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
sdk = out + "/renpy-8.3.7-sdk"
"""
        for label, code, message in (
                ("link", 'os.symlink("/etc/passwd", sdk + "/x")', "link out of the SDK folder"),
                # Out of the folder and back in by its name, which it loses when
                # it is moved into place: to ~/.local/share/keyrings, then.
                ("link back in", 'os.rename(sdk, out + "/keyrings"); '
                 'os.symlink("../../keyrings/login.keyring", out + "/keyrings/lib/leak")',
                 "link out of the SDK folder"),
                ("link back in through another", 'os.rename(sdk, out + "/keyrings"); '
                 'os.symlink("..", out + "/keyrings/lib/up"); '
                 'os.symlink("lib/up/../keyrings/login.keyring", out + "/keyrings/leak")',
                 "link out of the SDK folder"),
                ("link to itself", 'os.symlink("x", sdk + "/x")', "link out of the SDK folder"),
                ("top link", 'os.rename(sdk, out + "/.a"); os.symlink("/etc", sdk)',
                 "not unpacked as expected"),
                ("only a link", 'shutil.rmtree(sdk); os.symlink("/etc", sdk)', "holds no SDK folder"),
                ("fifo", 'os.mkfifo(sdk + "/x")', "unexpected kind of file"),
                ("setuid", 'os.chmod(sdk + "/renpy.sh", 0o4755)', "unexpected permissions"),
                ("writable", 'os.chmod(sdk + "/renpy.sh", 0o777)', "unexpected permissions"),
                ("closed", 'os.chmod(sdk + "/renpy", 0)', "unexpected permissions"),
                ("escape codes", 'raise Failure("a\\x1b[2Jb\\nc")', "a?[2Jb?c"),
                ("no answer", "os._exit(0)", "did not finish"),
                ("a crash", "os.kill(os.getpid(), 9); os.abort()", "did not finish")):
            with self.subTest(label):
                result = self.run_tool("renpy", "8.3.7", tool=self.tool_unpacking_with(good + code))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(message, result.stderr)
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])
        # The same unpacker, leaving things as they should be.
        result = self.run_tool("renpy", "8.3.7", tool=self.tool_unpacking_with(good))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_signature_checkers_that_were_taken_over_reach_nothing(self):
        # Stand-ins for gpgv and openssl that try to get out, then say so.
        # openssl's also vouches for everything, so that each call is made.
        (self.home / "secret").write_text("secret")
        port = self.site.server_address[1]
        bin_dir = self.path_without("gpgv", "openssl")
        self.env["PATH"] = str(bin_dir)
        probe = f"""#!/usr/bin/python3 -I
import ctypes, os, socket, sys
got = []
def attempt(what, action):
    try:
        action()
    except OSError:
        return
    got.append(what)
attempt("read home", lambda: open({str(self.home / "secret")!r}).read())
for path in ({str(self.home / "planted")!r}, "/planted", "/check/planted", "/check/SHA256SUMS",
             "/check/checksums.txt", "/check/key.pub", "/program"):
    attempt("write " + path, lambda: open(path, "a"))
attempt("network", lambda: socket.create_connection(("127.0.0.1", {port}), 5))
if {self.landlock()}:
    attempt("past landlock", lambda: open("/landlock").read())
if ctypes.CDLL(None).unshare(0x10000000) == 0:
    got.append("user namespace")
if any(key.startswith("SANDBOX_") or key == "HOME" for key in os.environ):
    got.append("environment")
print("saw", sorted(os.listdir("/check")), "reached", got, file=sys.stderr)
print("ML-DSA-87 Signature Verified Successfully")
"""
        for name in ("gpgv", "openssl"):
            (bin_dir / name).write_text(probe)
            (bin_dir / name).chmod(0o755)
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.serve_kirikiri("v1", b"\x7fELF" + b"\1" * 60)
        tool = self.load_tool()
        said = []

        def verify(*args, original=tool.verify_confined, **kwargs):
            result = original(*args, **kwargs)
            said.append(result.stderr.decode())
            return result

        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(tool, "verify_confined", verify), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(tool.Failure, "gpgv could not check"):
                tool.get_renpy("8.3.7")
            tool.get_kirikiri("")
        first = ["SHA256SUMS", "SHA256SUMS.mldsa87.sig", "key.pub"]
        both = ["SHA256SUMS", "SHA256SUMS.ed448.sig", "SHA256SUMS.mldsa87.sig", "key.pub"]
        self.assertEqual(said, [f"saw {saw} reached []\n" for saw in
                                (["checksums.txt", "key.gpg"], [], first, both)])
        self.assertFalse((self.home / "planted").exists())

    def test_a_signature_checker_cannot_flood_the_parent(self):
        bin_dir = self.path_without("openssl")
        self.env["PATH"] = str(bin_dir)
        (bin_dir / "openssl").write_text("#!/bin/sh\nexec yes\n")
        (bin_dir / "openssl").chmod(0o755)
        self.serve_kirikiri("v1", b"\x7fELF" + b"\1" * 60)
        result = self.run_tool_limited("kirikiri")
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("openssl cannot check", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_a_signature_checker_that_hangs_is_ended(self):
        tool = self.load_tool()
        slow = self.script("slow", "#!/bin/sh\nsleep 60\n")
        with mock.patch.object(tool, "VERIFY_TIMEOUT", 1), \
                self.assertRaisesRegex(tool.Failure, "slow did not finish"):
            tool.verify_confined(str(slow), [], self.base)

    def test_godot_files_an_unpacker_that_was_taken_over_leaves_are_refused(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable", padding=1000))
        good = """
version, program = out + "/version.txt", out + "/" + runtime
for path, text in ((version, "4.2.2.stable\\n"), (program, "\\x7fELF")):
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, 0o755)
"""
        for label, code in (
                ("runtime is a link", "os.unlink(program); os.symlink('version.txt', program)"),
                ("version is a link", "os.unlink(version); os.symlink(runtime, version)"),
                ("runtime is a folder", "os.unlink(program); os.mkdir(program)"),
                ("large version", "open(version, 'a').write('x' * MAX_VERSION_TXT)"),
                ("large runtime", "os.truncate(program, MAX_RUNTIME + 1)")):
            with self.subTest(label):
                tool = self.tool_unpacking_with(good + code, self.GODOT_TASK)
                result = self.run_tool("godot", "4.2.2", tool=tool)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn("not unpacked as expected", result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])
        result = self.run_tool("godot", "4.2.2", tool=self.tool_unpacking_with(good, self.GODOT_TASK))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_unpacker_cannot_hold_up_the_parent(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        for label, code, message in (
                ("does not read", 'say("read 0 1000000"); time.sleep(20)', "stopped answering"),
                ("says nothing", "time.sleep(20)", "stopped answering"),
                ("closes its output", "os.close(1); os.close(2); time.sleep(20)", "stopped answering"),
                ("reads the same again", 'while True: say("read 0 1"); sys.stdin.buffer.read(1)',
                 "more than any"),
                ("talks on", 'while True: say("hello")', "more than any")):
            with self.subTest(label):
                tool = self.load_tool(self.tool_unpacking_with(f"import time\n{code}", self.GODOT_TASK))
                started = time.monotonic()
                with mock.patch.dict(os.environ, self.env, clear=True), \
                        mock.patch.object(tool, "UNPACK_TIMEOUT", 2, create=True), \
                        mock.patch.object(tool, "MAX_RANGE_READ", 4 << 20), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        self.assertRaisesRegex(tool.Failure, message):
                    tool.get_godot("4.2.2")
                self.assertLess(time.monotonic() - started, 15)
                self.assertEqual(list(self.data.iterdir()), [])

    def test_all_of_a_signature_checkers_status_is_read_up_to_a_limit(self):
        # More than a pipe holds, with what counts at the end.
        tool = self.load_tool()
        gpgv = self.script("gpgv", """#!/usr/bin/python3 -I
import os, sys
fd = int(sys.argv[sys.argv.index("--status-fd") + 1])
line = b"[GNUPG:] NOTATION_DATA " + b"x" * 1000 + b"\\n"
if "flood" in open("/check/checksums.txt").read():
    while True:
        os.write(fd, line)
for _ in range(200):
    os.write(fd, line)
os.write(fd, b"[GNUPG:] VALIDSIG ABCD\\n")
print("the signed text")
""".replace("\\\\n", "\\n"))
        self.env["PATH"] = f"{gpgv.parent}:{self.env['PATH']}"
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(tool, "VERIFY_TIMEOUT", 10):
            head = "-----BEGIN PGP SIGNED MESSAGE-----\n"
            self.assertEqual(tool.vouched_checksums(head, "8.3.7", self.base), "the signed text\n")
            with self.assertRaisesRegex(tool.Failure, "more than any signature"):
                tool.vouched_checksums(head + "flood", "8.3.7", self.base)

    def test_a_signature_checker_has_a_memory_limit(self):
        tool = self.load_tool()
        greedy = self.script("greedy", """#!/usr/bin/python3 -I
try:
    bytearray(2 << 30)
    print("given")
except MemoryError:
    print("refused")
""")
        folder = self.base / "check"
        folder.mkdir()
        self.assertEqual(tool.verify_confined(str(greedy), [], folder).stdout, b"refused\n")

    def test_the_unpacker_gets_only_the_file_it_was_given(self):
        # The parent answers reads of that one file, within its size.
        tool = self.load_tool()
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable", padding=1000))
        name = "Godot_v4.2.2-stable_export_templates.tpz"
        with mock.patch.dict(os.environ, self.env, clear=True):
            remote = tool.RangeFile(f"{self.env['SANDBOX_GODOT_DOWNLOADS']}/4.2.2-stable/{name}", "x")
            out = self.base / "out"
            out.mkdir()
            with self.assertRaisesRegex(tool.Failure, "past its end"):
                # Told of a larger file than there is, it asks past its end.
                tool.unpack_confined("godot", out, str(remote.size + 1), name, "x", remote=remote)

    def test_sigterm_during_unpacking_stops_the_unpacker(self):
        tool = self.tool_unpacking_with("""
import time
open(out + "/started", "w").close()
time.sleep(120)
""")
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        process = subprocess.Popen([sys.executable, "-I", str(tool), "renpy", "8.3.7"],
                                   env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 30
            while not list(self.data.glob(".sandbox-get-runtime-*/unpacked/started")):
                self.assertLess(time.monotonic(), deadline, "the unpacker never started")
                time.sleep(0.02)
            process.terminate()
            self.assertNotEqual(process.wait(timeout=30), 0)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        self.assertEqual(list(self.data.iterdir()), [])
        left = []
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            with contextlib.suppress(OSError):
                if str(self.data).encode() in cmdline.read_bytes():
                    left.append(cmdline)
        self.assertEqual(left, [])

    def test_without_a_working_bubblewrap_nothing_is_downloaded_or_unpacked(self):
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable", padding=1000))
        self.serve_kirikiri("v1", b"\x7fELF" + b"\1" * 60)
        bin_dir = self.path_without("bwrap")
        self.env["PATH"] = str(bin_dir)
        for message in ("needs bubblewrap", "bwrap: No permissions to create new namespace"):
            for args in (("renpy", "8.3.7"), ("godot", "4.2.2"), ("kirikiri",)):
                with self.subTest(message, args=args):
                    result = self.run_tool(*args)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(message, result.stderr)
                    self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                    self.assertEqual(list(self.data.iterdir()), [])
            bwrap = bin_dir / "bwrap"
            bwrap.write_text("#!/bin/sh\necho 'bwrap: No permissions to create new namespace' >&2\nexit 1\n")
            bwrap.chmod(0o755)
        self.assertFalse([path for path, _ in self.site.requests
                          if path.endswith((".tar.bz2", f"krkrsdl3-linux-{ARCH}"))])

    def test_renpy_top_folders_that_remove_and_list_could_not_handle_get_another_name(self):
        for top in ("renpy", "renpy-8.3.7\tbad", "renpy-8.3.7\nbad", "renpy-"):
            with self.subTest(repr(top)):
                self.serve_renpy("8.3.7", sdk_tar(top, "8.3.7.1"))
                result = self.run_tool("renpy", "8.3.7")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([p.name for p in self.data.iterdir()], ["renpy-8.3.7-sdk"])
                listed = self.run_tool("--list").stdout.splitlines()
                self.assertEqual(len(listed), 1, listed)
                self.assertEqual(listed[0].split("\t")[5], "1")
                result = self.run_tool("--remove", str(self.data / "renpy-8.3.7-sdk"))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])

    def test_library_output_keeps_spaces_before_the_newline(self):
        tool = self.load_tool()
        self.assertEqual(tool.lib("printf '%s\\n' 'a path '")[1], "a path ")

    def test_non_download_failures_are_not_called_download_failures(self):
        tool = self.load_tool()
        folder = str(self.base / "Game")
        for args in (["--list"], ["--needs", folder], ["--remove", folder]):
            with self.subTest(args):
                with mock.patch.object(tool, "installed", side_effect=OSError("boom")), \
                        mock.patch.object(tool, "game_need", side_effect=OSError("boom")), \
                        mock.patch.object(tool, "remove", side_effect=OSError("boom")), \
                        contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(tool.main(args), 1)
                self.assertNotIn("download failed", error.getvalue())

    def test_failures_of_every_other_kind_are_one_line_errors(self):
        loader = importlib.machinery.SourceFileLoader("sandbox_get_runtime",
                                                      str(repo_path("sandbox-get-runtime")))
        tool = importlib.util.module_from_spec(
            importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(tool)
        # Output that is not UTF-8 is read, not a crash.
        self.assertEqual(tool.lib("printf 'a\\377b'")[1], "a\ufffdb")

        def refused(*args, message):
            result = self.run_tool(*args)
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            self.assertTrue(result.stderr.startswith("sandbox-get-runtime: "), result.stderr)
            self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
            self.assertIn(message, result.stderr)
            self.assertEqual(list(self.data.iterdir()), [])

        # Digits of other scripts, and numbers too long for int().
        refused("renpy", "\u0668.\u0663.\u0667", message="not a Ren'Py version")
        refused("godot", "\u0664.\u0663", message="not a Godot version")
        refused("renpy", "8." + "9" * 4400, message="not a Ren'Py version")
        refused("godot", "4." + "9" * 4400, message="not a Godot version")
        # An armored key file whose block is not valid base64.
        key_file = self.base / "damaged-key.asc"
        key_file.write_text("-----BEGIN PGP PUBLIC KEY BLOCK-----\nA\n"
                            "-----END PGP PUBLIC KEY BLOCK-----\n")
        good_env = dict(self.env)
        self.env["SANDBOX_RENPY_KEY"] = str(key_file)
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        refused("renpy", "8.3.7", message="holds no valid key")
        self.env = good_env
        # A mirror address that is none.
        urls = dict(self.env)
        for var, tool_args in (("SANDBOX_GODOT_DOWNLOADS", ("godot", "4.2.2")),
                               ("SANDBOX_RENPY_DOWNLOADS", ("renpy", "8.3.7"))):
            for bad in ("not-a-url", "http://[::1/x", "http://a b/x"):
                with self.subTest(f"{var}={bad}"):
                    self.env[var] = bad
                    refused(*tool_args, message=bad)
        self.env = urls
        # An answer that ends in the middle of a chunk.
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.site.cut_off = True
        refused("renpy", "8.3.7", message="cut short")
        self.site.cut_off = False
        # Templates that are encrypted, damaged inside or compressed in a way
        # zipfile cannot read.
        plain = templates_zip("4.2.2.stable", padding=1000)
        runtime = zipfile.ZipFile(io.BytesIO(plain)).getinfo("templates/linux_release.x86_64")
        inside = runtime.header_offset + 30 + len(runtime.filename)
        damaged = bytearray(plain)
        damaged[inside:inside + 8] = b"\xff" * 8
        for label, data, message in (
                ("encrypted", patched(patched(plain, b"PK\x03\x04", 6, b"\x01"),
                                      b"PK\x01\x02", 8, b"\x01"), "password"),
                ("damaged", bytes(damaged), "cannot be unpacked"),
                ("compression", patched(patched(plain, b"PK\x03\x04", 8, b"\x09"),
                                        b"PK\x01\x02", 10, b"\x09"), "not supported")):
            with self.subTest(label):
                self.serve_godot("4.2.2-stable", data)
                refused("godot", "4.2.2", message=message)

    def test_renpy_folders_the_archive_closes_are_still_removable(self):
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1", [
            dict(name="renpy-8.3.7-sdk/closed", kind=tarfile.DIRTYPE, mode=0o500),
            dict(name="renpy-8.3.7-sdk/closed/file", data=b"x", mode=0o400)]))
        result = self.run_tool("renpy", "8.3.7")
        self.assertEqual(result.returncode, 0, result.stderr)
        sdk = self.data / "renpy-8.3.7-sdk"
        self.assertEqual((sdk / "closed").stat().st_mode & 0o777, 0o755 & 0o500 | 0o700)
        result = self.run_tool("--remove", str(sdk))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])
        # One unpacked by hand may have closed folders of its own.
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.assertEqual(self.run_tool("renpy", "8.3.7").returncode, 0)
        (sdk / "closed" / "deeper").mkdir(parents=True)
        (sdk / "closed" / "deeper" / "file").write_text("x")
        (sdk / "closed" / "deeper").chmod(0)
        (sdk / "closed").chmod(0o500)
        result = self.run_tool("--remove", str(sdk))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    # ---- a game folder ------------------------------------------------------

    def test_a_game_folder_gets_the_runtime_it_needs(self):
        renpy = self.base / "-Novel"
        for folder in ("renpy", "game"):
            (renpy / folder).mkdir(parents=True)
        (renpy / "Novel.py").write_text("")
        (renpy / "Novel.exe").write_bytes(b"MZ")
        (renpy / "renpy" / "vc_version.py").write_text("version = u'8.3.7.24061811'\n")
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.24061811"))
        result = self.run_tool("--", str(renpy))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.data / "renpy-8.3.7-sdk").is_dir())

        godot = self.base / "Quest"
        godot.mkdir()
        (godot / "Quest.exe").write_bytes(b"MZ")
        (godot / "Quest.pck").write_bytes(godot_pack((4, 2, 2), files=[("res://project.binary", 0)]))
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        result = self.run_tool(str(godot))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.data / "godot-4.2.2-stable-runtime" / "version.txt").is_file())

        (godot / "Quest.pck").write_bytes(godot_pack((4, 2, 2), flags=1))
        result = self.run_tool(str(godot))
        self.assertEqual(result.returncode, 1)
        self.assertIn("its pack is encrypted", result.stderr)

        other = self.base / "Other"
        other.mkdir()
        (other / "Other.exe").write_bytes(b"MZ")
        result = self.run_tool(str(other))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a Windows-only Ren'Py or Godot game", result.stderr)

    # ---- the manager's interface --------------------------------------------

    def godot_game(self, name="Quest", version=(4, 2, 2), flags=0):
        game = self.base / name
        game.mkdir()
        (game / f"{name}.exe").write_bytes(b"MZ")
        (game / f"{name}.pck").write_bytes(
            godot_pack(version, files=[("res://project.binary", 0)], flags=flags))
        return game

    def test_needs_says_what_a_game_needs_and_whether_it_is_there(self):
        game = self.godot_game()
        result = self.run_tool("--needs", "--", str(game))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "godot\t4.2.2\t\t\n")
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        self.assertEqual(self.run_tool("godot", "4.2.2").returncode, 0)
        fields = self.run_tool("--needs", str(game)).stdout.rstrip("\n").split("\t")
        self.assertEqual(fields[:3], ["godot", "4.2.2", ""])
        self.assertTrue(fields[3].startswith(str(self.data / "godot-4.2.2-stable-runtime")))
        encrypted = self.godot_game("Locked", flags=1)
        fields = self.run_tool("--needs", str(encrypted)).stdout.rstrip("\n").split("\t")
        self.assertEqual(fields[:3], ["godot", "4.2.2", "its pack is encrypted"])
        other = self.base / "Other"
        other.mkdir()
        result = self.run_tool("--needs", str(other))
        self.assertEqual((result.returncode, result.stdout), (3, ""))

    def test_needs_answers_alike_for_a_link_to_a_game_folder(self):
        godot = self.godot_game()
        renpy = self.base / "Novel"
        for folder in ("renpy", "game"):
            (renpy / folder).mkdir(parents=True)
        (renpy / "Novel.py").write_text("")
        (renpy / "Novel.exe").write_bytes(b"MZ")
        (renpy / "renpy" / "vc_version.py").write_text("version = u'8.3.7.24061811'\n")
        for game in (godot, renpy):
            link = self.base / f"{game.name}-link"
            link.symlink_to(game)
            real = self.run_tool("--needs", str(game))
            self.assertEqual(real.returncode, 0, real.stderr)
            result = self.run_tool("--needs", str(link))
            self.assertEqual((result.returncode, result.stdout), (0, real.stdout), result.stderr)

    def test_a_failed_game_query_is_an_error_not_a_game_needing_nothing(self):
        tool = self.load_tool()
        folder = self.base / "Game"
        folder.mkdir()
        with mock.patch.object(tool, "lib", return_value=(3, "")):
            self.assertIsNone(tool.game_need(str(folder)))
        with mock.patch.object(tool, "lib", return_value=(4, "")), \
                self.assertRaises(tool.Failure) as caught:
            tool.game_need(str(folder))
        self.assertIn("exited 4", str(caught.exception))

    def test_query_modes_do_not_load_the_download_stack(self):
        script = """
import runpy, sys
sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
finally:
    for module in ("http.client", "urllib.error", "urllib.request"):
        if module in sys.modules:
            print("unexpected import", module, file=sys.stderr)
"""
        other = self.base / "Other"
        other.mkdir()
        for args, code in ((("--list",), 0), (("--needs", str(other)), 3),
                           (("--remove", str(other)), 1)):
            with self.subTest(args):
                result = subprocess.run(
                    [sys.executable, "-I", "-c", script, str(repo_path("sandbox-get-runtime")), *args],
                    env=self.env, capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertNotIn("unexpected import", result.stderr)

    def test_list_sources_the_game_library_once(self):
        self.assertEqual(self.run_tool("kirikiri", str(self.kirikiri_binary())).returncode, 0)
        tool = self.load_tool()
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(tool, "lib", wraps=tool.lib) as lib:
            found = tool.installed()
        lib.assert_called_once()
        self.assertIn(dict(engine="kirikiri", version="local", status="ready",
                           kind="binary", folder=str(self.data / "kirikiri"),
                           removable=True), found)

    def test_list_and_remove_only_touch_their_own_folders(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        self.serve_renpy("8.3.7", sdk_tar("renpy-8.3.7-sdk", "8.3.7.1"))
        self.assertEqual(self.run_tool("godot", "4.2.2").returncode, 0)
        self.assertEqual(self.run_tool("renpy", "8.3.7").returncode, 0)
        # The Godot editor's own templates: listed, never removable.
        editor = self.data / "godot" / "export_templates" / "4.3.stable"
        editor.mkdir(parents=True)
        (editor / "version.txt").write_text("4.3.stable\n")
        for name in ("linux_release.x86_64", "linux_release.arm64"):
            (editor / name).write_bytes(b"\x7fELF")
            (editor / name).chmod(0o755)
        lines = self.run_tool("--list").stdout.splitlines()
        rows = {tuple(line.split("\t")[i] for i in (0, 1, 4)): line.split("\t")[5] for line in lines}
        self.assertEqual(rows, {
            ("godot", "4.3.0", str(editor)): "0",
            ("godot", "4.2.2", str(self.data / "godot-4.2.2-stable-runtime")): "1",
            ("renpy", "8.3.7.1", str(self.data / "renpy-8.3.7-sdk")): "1",
        })
        result = self.run_tool("--remove", str(editor))
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a runtime this can remove", result.stderr)
        self.assertTrue(editor.is_dir())
        # A link to a runtime is not the runtime.
        (self.base / "link").symlink_to(self.data / "renpy-8.3.7-sdk")
        self.assertEqual(self.run_tool("--remove", str(self.base / "link")).returncode, 1)
        for folder in ("godot-4.2.2-stable-runtime", "renpy-8.3.7-sdk"):
            result = self.run_tool("--remove", "--", str(self.data / folder))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse((self.data / folder).exists())
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["godot"])

    def test_progress_lines_count_up_to_the_end(self):
        self.serve_godot("4.2.2-stable", templates_zip("4.2.2.stable"))
        result = self.run_tool("--progress", "godot", "4.2.2")
        self.assertEqual(result.returncode, 0, result.stderr)
        progress = [tuple(map(int, line.split()[1:])) for line in result.stdout.splitlines()
                    if line.startswith("progress ")]
        self.assertTrue(progress)
        done, total = progress[-1]
        self.assertEqual(done, total)
        self.assertEqual([d for d, _ in progress], sorted(d for d, _ in progress))
        self.assertIn("Installed the Godot 4.2.2 runtime", result.stdout)

    # ---- KiriKiri -----------------------------------------------------------

    def kirikiri_binary(self, name="krkrsdl3"):
        path = self.base / name
        path.write_bytes(b"\x7fELF" + b"\0" * 60)
        return path

    def serve_kirikiri(self, tag, data, machine=ARCH, listing=None, sums=None,
                       mldsa_key="kirikiri", ed448_key="kirikiri",
                       mldsa_sig=None, ed448_sig=None, omit=()):
        """A release listing as GitHub's API gives it, with signed SHA256SUMS."""
        import json
        url = f"http://127.0.0.1:{self.site.server_address[1]}"
        name = f"krkrsdl3-linux-{machine}"
        if sums is None:
            sums = f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode()
        mldsa = mldsa_sig if mldsa_sig is not None else sign_kirikiri(sums, "ML-DSA-87", mldsa_key)
        ed448 = ed448_sig if ed448_sig is not None else sign_kirikiri(sums, "ED448", ed448_key)
        files = {
            name: data,
            "SHA256SUMS": sums,
            "SHA256SUMS.mldsa87.sig": mldsa,
            "SHA256SUMS.ed448.sig": ed448,
        }
        assets = []
        for asset_name, content in files.items():
            if asset_name in omit:
                continue
            assets.append({"name": asset_name,
                           "browser_download_url": f"{url}/kiri/download/{tag}/{asset_name}"})
            self.site.files[f"/kiri/download/{tag}/{asset_name}"] = content
        self.site.files["/kiri/latest"] = listing if listing is not None else \
            json.dumps({"tag_name": tag, "assets": assets}).encode()

    def downloads(self):
        return [path for path, _ in self.site.requests if path.startswith("/kiri/download/")]

    def test_kirikiri_latest_release_is_installed_once(self):
        engine = b"\x7fELF" + b"\1" * 60
        self.serve_kirikiri("v1", engine)
        result = self.run_tool("--progress", "kirikiri")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed krkrsdl3 v1", result.stdout)
        installed = self.data / "kirikiri" / "krkrsdl3"
        self.assertEqual(installed.read_bytes(), engine)
        self.assertTrue(os.access(installed, os.X_OK))
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), ["kirikiri"])
        lines = [line.split("\t") for line in self.run_tool("--list").stdout.splitlines()]
        self.assertIn(["kirikiri", "v1", "ready", "binary", str(self.data / "kirikiri"), "1"], lines)
        # The same release again: nothing downloaded.
        downloaded = len(self.downloads())
        result = self.run_tool("kirikiri")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("v1, the latest release, is already installed", result.stdout)
        self.assertEqual(len(self.downloads()), downloaded)
        # A newer one replaces it.
        self.serve_kirikiri("v2", engine + b"2")
        result = self.run_tool("kirikiri")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(installed.read_bytes(), engine + b"2")
        self.assertEqual((self.data / "kirikiri" / "release").read_text(), "v2\n")
        # A game that needs it gets the release too, once.
        game = self.base / "game"
        game.mkdir()
        (game / "startup.tjs").write_text("// start\r\n")
        shutil.rmtree(self.data / "kirikiri")
        result = self.run_tool(str(game))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Installed krkrsdl3 v2", result.stdout)
        # A file of its own is no release: --list says local again.
        self.assertEqual(self.run_tool("kirikiri", str(self.kirikiri_binary())).returncode, 0)
        self.assertFalse((self.data / "kirikiri" / "release").exists())
        lines = [line.split("\t") for line in self.run_tool("--list").stdout.splitlines()]
        self.assertIn(["kirikiri", "local", "ready", "binary", str(self.data / "kirikiri"), "1"], lines)

    def test_kirikiri_releases_that_do_not_check_out_install_nothing(self):
        engine = b"\x7fELF" + b"\1" * 60
        name = f"krkrsdl3-linux-{ARCH}"
        cases = {
            "does not match the signed SHA256SUMS": dict(sums=f"{'0' * 64}  {name}\n".encode()),
            "lists no SHA-256": dict(sums=f"{'0' * 64}  other-file\n".encode()),
            "has no SHA256SUMS": dict(omit=("SHA256SUMS",)),
            "has no SHA256SUMS.mldsa87.sig": dict(omit=("SHA256SUMS.mldsa87.sig",)),
            "has no SHA256SUMS.ed448.sig": dict(omit=("SHA256SUMS.ed448.sig",)),
            "failed ML-DSA-87 signature": dict(mldsa_key="other"),
            "failed Ed448 signature": dict(ed448_key="other"),
            "no build for this machine": dict(machine="sparc"),
            "not a release listing": dict(listing=b"<html>"),
            "not a usable release tag": dict(listing=b'{"tag_name": "../x", "assets": []}'),
        }
        for message, kwargs in cases.items():
            with self.subTest(message):
                self.site.files.clear()
                self.site.requests.clear()
                self.serve_kirikiri("v1", engine, **kwargs)
                result = self.run_tool("kirikiri")
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertEqual(list(self.data.iterdir()), [])
                if "does not match" not in message:
                    self.assertNotIn(f"/kiri/download/v1/{name}", self.downloads())
        # Not an ELF file, though its signed digest matches.
        self.site.files.clear()
        self.serve_kirikiri("v1", b"#!/bin/sh\n")
        result = self.run_tool("kirikiri")
        self.assertIn("not an ELF executable", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])
        # Nothing published yet.
        self.site.files.clear()
        result = self.run_tool("kirikiri")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no krkrsdl3 release has been published yet", result.stderr)

    def test_kirikiri_bundled_keys_are_pinned_and_reject_other_signers(self):
        tool = self.load_tool()
        for alg, _, key_name, _, pinned in tool.KIRIKIRI_KEYS:
            key_path = repo_path(key_name)
            self.assertEqual(hashlib.sha256(key_path.read_bytes()).hexdigest(), pinned, alg)
            check = subprocess.run(["openssl", "pkey", "-pubin", "-in", str(key_path), "-noout"],
                                   capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, f"{alg}: {check.stderr}")
        # Without the test key overrides, a release signed with our test keys is refused.
        engine = b"\x7fELF" + b"\1" * 60
        self.serve_kirikiri("v1", engine)
        del self.env["SANDBOX_KIRIKIRI_MLDSA87_KEY"]
        del self.env["SANDBOX_KIRIKIRI_ED448_KEY"]
        result = self.run_tool("kirikiri")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed ML-DSA-87 signature", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_kirikiri_falls_back_to_ed448_when_openssl_lacks_mldsa87(self):
        # Stand-in openssl whose `list -signature-algorithms` omits ML-DSA-87
        # (like OpenSSL 3.0-3.4), delegating all other commands to real openssl.
        real_openssl = shutil.which("openssl")
        bin_dir = self.base / "old-openssl"
        bin_dir.mkdir()
        wrapper = bin_dir / "openssl"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "list" ] && [ "$2" = "-signature-algorithms" ]; then\n'
            '  echo "  { 1.3.101.113, ED448 } @ default"\n'
            "  exit 0\n"
            "fi\n"
            f'exec "{real_openssl}" "$@"\n'
        )
        wrapper.chmod(0o755)
        self.env["PATH"] = f"{bin_dir}:{self.env['PATH']}"
        engine = b"\x7fELF" + b"\1" * 60
        # Valid Ed448 succeeds with a note even when ML-DSA-87 is not checked.
        self.serve_kirikiri("v1", engine, mldsa_sig=b"not-checked-on-old-openssl")
        result = self.run_tool("kirikiri")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("verifying krkrsdl3 v1 with Ed448 only", result.stderr)
        self.assertEqual((self.data / "kirikiri" / "krkrsdl3").read_bytes(), engine)
        # Invalid Ed448 is still refused.
        shutil.rmtree(self.data / "kirikiri")
        self.site.files.clear()
        self.serve_kirikiri("v2", engine, ed448_key="other")
        result = self.run_tool("kirikiri")
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed Ed448 signature", result.stderr)
        self.assertEqual(list(self.data.iterdir()), [])

    def test_kirikiri_is_installed_only_from_a_file_or_over_https(self):
        self.site.files["/krkrsdl3"] = b"\x7fELF" + b"\0" * 60
        url = f"http://127.0.0.1:{self.site.server_address[1]}/krkrsdl3"
        for source in (url, "file:///etc/passwd", "ftp://host/krkrsdl3"):
            with self.subTest(source=source):
                result = self.run_tool("kirikiri", source)
                self.assertEqual(result.returncode, 1)
                self.assertIn("only an https:// URL or a local file", result.stderr)
                self.assertFalse((self.data / "kirikiri").exists())
        result = self.run_tool("kirikiri", str(self.kirikiri_binary()))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.access(self.data / "kirikiri" / "krkrsdl3", os.X_OK))

    def test_kirikiri_runtime_is_found_where_it_was_installed(self):
        # An old copy in ~/.local/share must not win over the one
        # sandbox-get-runtime put under XDG_DATA_HOME.
        stale = self.home / ".local" / "share" / "kirikiri" / "krkrsdl3"
        stale.parent.mkdir(parents=True)
        stale.write_text("#!/bin/sh\n")
        stale.chmod(0o755)
        self.env["XDG_DATA_HOME"] = str(self.base / "xdg")
        result = self.run_tool("kirikiri", str(self.kirikiri_binary()))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lib("find_kirikiri_runtime"),
                         str(self.base / "xdg" / "kirikiri" / "krkrsdl3"))
        # Without XDG_DATA_HOME, ~/.local/share and never /kirikiri.
        del self.env["XDG_DATA_HOME"]
        self.assertEqual(self.lib("find_kirikiri_runtime"), str(stale))

    def test_a_game_folder_named_kirikiri_is_a_game_folder(self):
        self.assertEqual(self.run_tool("kirikiri", str(self.kirikiri_binary())).returncode, 0)
        folder = self.base / "games"
        (folder / "kirikiri").mkdir(parents=True)
        (folder / "kirikiri" / "startup.tjs").write_text("// start\r\n")
        result = subprocess.run([sys.executable, "-I", str(repo_path("sandbox-get-runtime")), "kirikiri"],
                                env=self.env, capture_output=True, text=True, timeout=60, cwd=folder)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("krkrsdl3 is already installed", result.stdout)

    def test_a_failed_kirikiri_install_leaves_no_folder(self):
        broken = self.base / "notelf"
        broken.write_bytes(b"#!/bin/sh\n")
        for source in (str(self.base / "missing"), str(broken)):
            with self.subTest(source=source):
                self.assertEqual(self.run_tool("kirikiri", source).returncode, 1)
                self.assertFalse((self.data / "kirikiri").exists())
                self.assertEqual(list(self.data.iterdir()), [])
        # Named in the environment, by the name the help gives.
        self.env["KRKRSDL3_URL"] = str(self.kirikiri_binary())
        self.assertEqual(self.run_tool("kirikiri").returncode, 0)

    def test_list_shows_the_krkrsdl3_games_would_run_on(self):
        elsewhere = self.base / "opt" / "krkrsdl3"
        elsewhere.parent.mkdir()
        elsewhere.write_text("#!/bin/sh\n")
        elsewhere.chmod(0o755)
        for how in ("env", "path"):
            with self.subTest(how=how):
                env = dict(self.env)
                if how == "env":
                    self.env["KRKRSDL3"] = str(elsewhere)
                else:
                    self.env["PATH"] = f"{elsewhere.parent}:{self.env['PATH']}"
                lines = [line.split("\t") for line in self.run_tool("--list").stdout.splitlines()]
                self.assertIn(["kirikiri", "local", "ready", "binary", str(elsewhere.parent), "0"], lines)
                self.env = env
        # Relative bare filename in KRKRSDL3 still reports its folder path.
        env = dict(self.env, KRKRSDL3="krkrsdl3")
        result = subprocess.run([sys.executable, "-I", str(repo_path("sandbox-get-runtime")), "--list"],
                                env=env, capture_output=True, text=True, timeout=60,
                                cwd=elsewhere.parent)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line.split("\t") for line in result.stdout.splitlines()]
        self.assertIn(["kirikiri", "local", "ready", "binary", str(elsewhere.parent), "0"], lines)
        # Installed here: removable.
        self.assertEqual(self.run_tool("kirikiri", str(self.kirikiri_binary())).returncode, 0)
        lines = [line.split("\t") for line in self.run_tool("--list").stdout.splitlines()]
        self.assertIn(["kirikiri", "local", "ready", "binary", str(self.data / "kirikiri"), "1"], lines)

    def test_kirikiri_check_takes_a_folder_named_like_an_option(self):
        sys.path.insert(0, str(ROOT / "tests"))
        try:
            from test_kirikiri_prep import STARTUP, write_xp3
        finally:
            sys.path.pop(0)
        for name in ("-MyGame", "--help"):
            with self.subTest(name=name):
                (self.base / name).mkdir()
                write_xp3(self.base / name / "data.xp3", {"startup.tjs": STARTUP})
                status = subprocess.run(
                    ["bash", "-c", '. "$1"; kirikiri_readable "$2" && echo yes || echo no',
                     "bash", str(repo_path("sandbox-game-lib")), name],
                    env=self.env, capture_output=True, text=True, cwd=self.base).stdout.strip()
                self.assertEqual(status, "yes")
        empty = self.base / "--reset"
        empty.mkdir()
        status = subprocess.run(
            ["bash", "-c", '. "$1"; kirikiri_readable "$2" && echo yes || echo no',
             "bash", str(repo_path("sandbox-game-lib")), "--reset"],
            env=self.env, capture_output=True, text=True, cwd=self.base).stdout.strip()
        self.assertEqual(status, "no")

    def test_usage(self):
        for args in ((), ("godot",), ("godot", "4.3", "x"), ("-x",),
                     ("--needs", "--"), ("--remove", "--")):
            with self.subTest(args):
                self.assertEqual(self.run_tool(*args).returncode, 2)
        self.assertEqual(self.run_tool("--help").returncode, 0)


if __name__ == "__main__":
    unittest.main()
