"""The parallel test runner reports what unittest would, and loses nothing."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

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

    def test_a_file_that_does_not_load_is_a_failure(self):
        result = self.run_tests(text="import no_such_module\n")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("no_such_module", result.stdout)


if __name__ == "__main__":
    unittest.main()
