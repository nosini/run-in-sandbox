"""The parallel test runner reports what unittest would, and loses nothing."""
import importlib.util
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import paths  # noqa: E402,F401  (takes the user's settings out of the environment)

RUNNER = Path(__file__).resolve().parent / "run_parallel.py"

SAMPLE = '''
import os, signal, sys, time, unittest
from pathlib import Path
from paths import takes_turns

HERE = Path(__file__).resolve().parent

class Plain(unittest.TestCase):
    def test_passes(self):
        print("quiet about this")
    def test_fails(self):
        print("said by the failing test")
        self.fail("on purpose")
    def test_parts_fail(self):
        for part in "ab":
            with self.subTest(part=part):
                self.fail("part " + part)
    def test_skips(self):
        self.skipTest("not here")
    def test_takes_the_process_down(self):
        os._exit(3)
    def test_uses_low_descriptors(self):
        null = os.open(os.devnull, os.O_RDONLY)
        for fd in range(null + 1, 64):
            os.dup2(null, fd)
        os.closerange(null, 64)
    def test_reads_no_keyboard(self):
        self.assertEqual(sys.stdin.read(), "")
    def test_no_signal_is_ignored(self):
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
            self.assertNotEqual(signal.getsignal(sig), signal.SIG_IGN)
    def test_settings_are_gone(self):
        self.assertNotIn("SANDBOX_SEPARATE_UID", os.environ)

class NoSetUp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise RuntimeError("no fixture")
    def test_one(self): pass
    def test_two(self): pass

class SkippedSetUp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("no display")
    def test_one(self): pass
    def test_two(self): pass

@takes_turns("the lock")
class Turns(unittest.TestCase):
    def turn(self):
        lock = HERE / "lock"
        lock.mkdir()                    # fails if another has it
        time.sleep(0.1)
        lock.rmdir()
    test_a = test_b = test_c = test_d = turn
'''


class RunnerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="run-parallel-test-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_tests(self, *args, text=SAMPLE):
        (self.folder / "test_sample.py").write_text(text)
        # Started as a background job is: with these signals ignored.
        return subprocess.run(["/bin/sh", "-c", 'trap "" HUP INT QUIT; exec "$@"', "sh",
                               sys.executable, "-I", str(RUNNER), "-s", str(self.folder), *args],
                              env={"PATH": "/usr/bin:/bin", "SANDBOX_SEPARATE_UID": "systemd"},
                              capture_output=True, text=True, timeout=60)

    def test_every_outcome_is_reported(self):
        for jobs in ("1", "4"):
            with self.subTest(jobs=jobs):
                result = self.run_tests("-j", jobs)
                self.assertEqual(result.returncode, 1, result.stderr)
                failed = result.stdout.split("Failed:\n")[1].split()
                self.assertEqual(failed, ["test_sample." + name for name in (
                    "NoSetUp.test_one", "NoSetUp.test_two", "Plain.test_fails",
                    "Plain.test_parts_fail", "Plain.test_takes_the_process_down")])
                self.assertIn("Ran 17 of 17 tests", result.stdout)
                self.assertIn("FAILED (failed=5, skipped=3)", result.stdout)
                for text in ("on purpose", "part a", "part b", "the test process ended with status 3",
                             "RuntimeError: no fixture", "said by the failing test"):
                    self.assertIn(text, result.stdout)
                self.assertNotIn("quiet about this", result.stdout)

    def test_a_clean_run_and_a_choice_of_tests(self):
        result = self.run_tests("-v", "-k", "Turns", "-k", "test_passes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(re.findall(r"(?m)^\. +[\d.]+s  test_sample", result.stdout)), 5)
        self.assertIn("OK (failed=0, skipped=0)", result.stdout)
        # Nothing matching is no success.
        self.assertEqual(self.run_tests("-k", "nothing-like-it").returncode, 5)

    def failed(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        return result.stdout.split("Failed:\n")[1].strip().split("\n  ")

    def test_a_failed_teardown_is_reported_as_its_own(self):
        text = """
import os, unittest
from paths import takes_turns

def tearDownModule():
    raise RuntimeError("module left")

class A(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        raise RuntimeError("class left")
    def test_one(self): pass

class B(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise unittest.SkipTest("no display")
    def test_one(self): pass
    def test_two(self): pass

class C(unittest.TestCase):
    def test_one(self): pass
"""
        result = self.run_tests("-j", "1", text=text)
        self.assertEqual(self.failed(result), ["tearDownClass (test_sample.A)",
                                               "tearDownModule (test_sample)"])
        self.assertIn("Ran 4 of 4 tests", result.stdout)
        self.assertIn("FAILED (failed=2, skipped=2)", result.stdout)
        self.assertIn("class left", result.stdout)
        self.assertIn("module left", result.stdout)
        # With the next class taking the process down, and as the last thing run.
        result = self.run_tests("-j", "1", text=text.replace(
            'raise unittest.SkipTest("no display")', "os._exit(3)"))
        self.assertIn("  tearDownClass (test_sample.A)\n", result.stdout)
        self.assertIn("  test_sample.B.test_one\n", result.stdout)
        result = self.run_tests("-j", "1", "-k", "A.", text=text)
        self.assertEqual(self.failed(result), ["tearDownClass (test_sample.A)",
                                               "tearDownModule (test_sample)"])

    def test_a_process_lost_in_its_last_teardown_is_a_failure(self):
        result = self.run_tests(text="import os, unittest\ndef tearDownModule(): os._exit(4)\n"
                                     "class A(unittest.TestCase):\n    def test_one(self): pass\n")
        self.assertEqual(self.failed(result), ["a worker's last teardown"])
        self.assertIn("ended with status 4", result.stdout)

    def test_half_a_result_is_a_failure(self):
        # The process goes while it writes its result.
        result = self.run_tests("-j", "1", text="""
import os, unittest
class A(unittest.TestCase):
    def test_one(self):
        for fd in map(int, os.listdir("/proc/self/fd")):
            if fd >= 900:
                try:
                    os.write(fd, b'["te')
                except OSError:
                    pass
        os._exit(5)
    def test_two(self): pass
""")
        self.assertEqual(self.failed(result), ["test_sample.A.test_one"])
        self.assertIn("ended with status 5", result.stdout)
        self.assertIn("Ran 2 of 2 tests", result.stdout)
        # And a whole line that is no message.
        text = (self.folder / "test_sample.py").read_text()
        for line in ("nonsense", "123", "[]"):
            with self.subTest(line=line):
                result = self.run_tests("-j", "1", text=text.replace('["te', line + "\\n"))
                self.assertEqual(self.failed(result), ["test_sample.A.test_one"])
                self.assertIn("could not be read", result.stdout)
                self.assertIn("Ran 2 of 2 tests", result.stdout)

    def test_a_test_that_hangs_is_ended(self):
        result = self.run_tests("-j", "1", "--timeout", "1", text="""
import time, unittest
class A(unittest.TestCase):
    def test_one(self): time.sleep(50)
    def test_two(self): pass
""")
        self.assertEqual(self.failed(result), ["test_sample.A.test_one"])
        self.assertIn("no result after 1 seconds", result.stdout)
        self.assertIn("Ran 2 of 2 tests", result.stdout)

    def test_a_ctrl_c_ends_what_runs(self):
        (self.folder / "test_sample.py").write_text("""
import os, time, unittest
from pathlib import Path
class A(unittest.TestCase):
    def wait(self):
        Path(__file__).with_name(f"pid-{os.getpid()}").touch()
        time.sleep(50)
    test_a = test_b = test_c = test_d = wait
""")
        runner = subprocess.Popen([sys.executable, "-I", str(RUNNER), "-s", str(self.folder), "-j", "2"],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(runner.stdout.close)
        self.addCleanup(runner.wait)
        self.addCleanup(runner.kill)
        deadline = time.monotonic() + 20
        while len(pids := list(self.folder.glob("pid-*"))) < 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        runner.send_signal(signal.SIGINT)
        self.assertEqual(runner.wait(timeout=20), 130)
        self.assertIn("INTERRUPTED", runner.stdout.read())
        self.assertEqual(len(list(self.folder.glob("pid-*"))), 2)
        for pid in pids:
            self.assertFalse(Path("/proc", pid.name.removeprefix("pid-")).exists())

    def runner_module(self):
        spec = importlib.util.spec_from_file_location("run_parallel", RUNNER)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_a_stopped_worker_starts_nothing(self):
        (self.folder / "test_sample.py").write_text(SAMPLE)
        worker = self.runner_module().Worker(str(self.folder), 60)
        self.addCleanup(worker.log.close)
        worker.stop()
        self.assertIsNone(worker.run("test_sample.Plain.test_passes"))
        self.assertIsNone(worker.process)

    def test_an_error_in_the_runner_itself_is_a_failure(self):
        (self.folder / "test_sample.py").write_text(SAMPLE)
        module = self.runner_module()
        with mock.patch.object(module.Worker, "run", side_effect=OSError("no more processes")), \
                mock.patch.object(sys, "argv", ["run_parallel.py", "-s", str(self.folder), "-k", "test_passes"]), \
                mock.patch.object(sys, "path", [*sys.path]), mock.patch("builtins.print") as said:
            self.assertEqual(module.main(), 1)
        said = "\n".join(" ".join(map(str, call.args)) for call in said.call_args_list)
        self.assertIn("no more processes", said)
        self.assertIn("Ran 0 of 1 tests", said)
        self.assertIn("test_sample.Plain.test_passes", said)

    def test_a_negative_number_of_slowest_tests_is_refused(self):
        self.assertEqual(self.run_tests("--slowest", "-1").returncode, 2)

    def test_a_file_that_does_not_load_is_a_failure(self):
        result = self.run_tests(text="import no_such_module\n")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("no_such_module", result.stdout)


if __name__ == "__main__":
    unittest.main()
