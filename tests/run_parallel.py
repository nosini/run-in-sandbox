#!/usr/bin/env -S python3 -I
"""Runs the test suite in several processes at once.

  python3 tests/run_parallel.py                    everything
  python3 tests/run_parallel.py -k discord -k dri3 only tests whose name has one of these
  python3 tests/run_parallel.py -j 4 --slowest 20

Most of the suite's time goes into starting sandbox-game over and over, each
time in a temporary home of the test's own, so tests rarely get in each
other's way. Those that share something of the machine's are marked with
takes_turns (paths.py), and never run two of a group at a time.

Each worker process loads the whole suite and is handed one test after
another. What a test prints is shown only if it fails.
"""
import argparse
import collections
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
import paths  # noqa: E402,F401  (takes the user's settings out of the environment)

TEST_TIMEOUT = 300                      # for one test, before its worker is ended
FIRST_FD = 900                          # a worker's own pipes, below the usual limit of 1024


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def load(folder):
    """Test id -> test, in the order unittest runs them."""
    return {test.id(): test for test in flatten(unittest.TestLoader().discover(folder))}


def group_of(test):
    """The takes_turns group of a test, from its method or its class."""
    method = getattr(test, getattr(test, "_testMethodName", ""), None)
    return getattr(method, "takes_turns", None) or getattr(test, "takes_turns", None)


# ---- a worker ----------------------------------------------------------------

class HandedOut(unittest.TestSuite):
    """A suite whose tests arrive one by one on a pipe. It is one suite, so
    unittest makes a class's or module's fixtures once for a run of its tests."""
    _cleanup = False                    # there is no list to take finished tests from

    def __init__(self, tests, requests, results, result):
        super().__init__()
        self.tests, self.requests, self.results, self.result = tests, requests, results, result

    def __iter__(self):
        lists = ("errors", "failures", "skipped", "expectedFailures", "unexpectedSuccesses")
        fixture = []                    # what a fixture that did not work out reported
        for line in self.requests:
            name = json.loads(line)
            before = {key: len(getattr(self.result, key)) for key in lists}
            run_before, start = self.result.testsRun, time.monotonic()
            yield self.tests[name]
            sys.stdout.flush()
            sys.stderr.flush()
            found = []
            for key in lists:
                for entry in getattr(self.result, key)[before[key]:]:
                    test, text = entry if isinstance(entry, tuple) else (entry, "")
                    found.append((key, str(test), text))
            # A test that never started: its class's or module's setup failed
            # or skipped. unittest reports that once, for the first of them.
            if self.result.testsRun == run_before:
                fixture = found or fixture
                found = fixture or [("errors", name, "the test did not run\n")]
            else:
                fixture = []
            self.results.write(json.dumps([found, time.monotonic() - start]) + "\n")
            self.results.flush()


def worker(folder, requests, results):
    # Neither pipe is for what the tests start, and a few tests open
    # descriptors of a fixed number: these go out of their way.
    pipes = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, FIRST_FD) for fd in (requests, results)]
    for fd in (requests, results):
        os.close(fd)
    requests, results = pipes
    # A background job may have been started with these ignored, which every
    # program the tests start would inherit.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for sig in (signal.SIGQUIT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_DFL)
    with open(requests, encoding="utf-8") as lines, open(results, "w", encoding="utf-8") as out:
        result = unittest.TestResult()
        HandedOut(load(folder), lines, out, result).run(result)


# ---- the runner --------------------------------------------------------------

class Queue:
    """The tests still to run, and which groups have one running."""

    def __init__(self, tests):
        self.ready = threading.Condition()
        self.busy = set()
        self.stopped = False
        # Groups first, as they cannot catch up later; then the modules with
        # the most tests, so that the last to run are short ones.
        size = collections.Counter(type(test).__module__ for test in tests.values())
        self.waiting = sorted(
            ((name, group_of(test)) for name, test in tests.items()),
            key=lambda item: (item[1] is None, -size[item[0].split(".")[0]]))

    def take(self):
        """The next test and its group, or None when there are none left."""
        with self.ready:
            while self.waiting and not self.stopped:
                for index, (name, group) in enumerate(self.waiting):
                    if group is None or group not in self.busy:
                        del self.waiting[index]
                        if group is not None:
                            self.busy.add(group)
                        return name, group
                self.ready.wait()
            return None

    def done(self, group):
        with self.ready:
            self.busy.discard(group)
            self.ready.notify_all()

    def stop(self):
        with self.ready:
            self.stopped = True
            self.ready.notify_all()


class Worker:
    """One worker process, started again when a test takes it down."""

    def __init__(self, folder):
        self.folder = folder
        # Shared with the worker, position included: each write must go to the
        # end wherever run() last read.
        self.log = tempfile.TemporaryFile()
        fcntl.fcntl(self.log, fcntl.F_SETFL, fcntl.fcntl(self.log, fcntl.F_GETFL) | os.O_APPEND)
        self.shown = 0                  # how far the log has been read
        self.process = None

    def start(self):
        child_in, self.requests = os.pipe()
        self.results, child_out = os.pipe()
        # A session of its own, to end it with everything its tests started.
        # Nothing to read on stdin: a test's programs must not wait for a key.
        self.process = subprocess.Popen(
            [sys.executable, "-I", str(Path(__file__).resolve()), "-s", self.folder,
             "--worker", str(child_in), str(child_out)],
            pass_fds=(child_in, child_out), stdin=subprocess.DEVNULL,
            stdout=self.log, stderr=self.log, start_new_session=True)
        os.close(child_in)
        os.close(child_out)
        self.requests = open(self.requests, "w", encoding="utf-8")
        self.results = open(self.results, encoding="utf-8")

    def run(self, name):
        """(what went wrong, seconds, output) for one test."""
        if self.process is None:
            self.start()
        start = time.monotonic()
        late = threading.Timer(TEST_TIMEOUT, self.kill)
        late.start()
        try:
            self.requests.write(json.dumps(name) + "\n")
            self.requests.flush()
            line = self.results.readline()
        except OSError:
            line = ""
        finally:
            late.cancel()
        if line:
            found, seconds = json.loads(line)
        else:
            seconds = time.monotonic() - start
            status = self.end()
            why = f"no result after {TEST_TIMEOUT} seconds" if seconds >= TEST_TIMEOUT \
                else f"the test process ended with status {status}"
            found = [("errors", name, why + "\n")]
        self.log.seek(self.shown)
        output = self.log.read()
        self.shown += len(output)
        return found, seconds, output.decode("utf-8", "replace")

    def kill(self):
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (OSError, AttributeError):
            pass

    def end(self):
        """Let the worker finish its last fixtures, or end it. -> its status"""
        if self.process is None:
            return None
        for pipe in (self.requests, self.results):
            try:
                pipe.close()
            except OSError:
                pass
        # Its group goes before it is reaped: after that, the number could
        # already be that of some other process.
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not os.waitid(
                os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
            time.sleep(0.02)
        self.kill()
        status = self.process.wait()
        self.process = None
        return status


def main():
    parser = argparse.ArgumentParser(description="Run the test suite in several processes at once.")
    cpus = len(os.sched_getaffinity(0))
    parser.add_argument("-j", "--jobs", type=int, default=cpus,
                        help="tests to run at once (default: the processors, %(default)s)")
    parser.add_argument("-k", dest="patterns", action="append", default=[], metavar="TEXT",
                        help="only tests with TEXT in their name; may be repeated")
    parser.add_argument("-s", dest="folder", default=str(TESTS), metavar="DIR",
                        help="the folder with the tests (default: this one)")
    parser.add_argument("-v", "--verbose", action="store_true", help="name each test as it ends")
    parser.add_argument("--slowest", type=int, default=0, metavar="N", help="list the N slowest tests")
    parser.add_argument("--worker", nargs=2, type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args.folder, *args.worker)
        return 0
    if args.jobs < 1:
        parser.error("--jobs needs 1 or more")

    tests = {name: test for name, test in load(args.folder).items()
             if not args.patterns or any(text in name for text in args.patterns)}
    if not tests:
        print("no tests match", file=sys.stderr)
        return 5
    queue, lock = Queue(tests), threading.Lock()
    problems, skipped, times = [], [], {}
    workers = [Worker(args.folder) for _ in range(min(args.jobs, len(tests)))]
    start = time.monotonic()

    def report(name, found, seconds, output):
        bad = [entry for entry in found if entry[0] in ("errors", "failures", "unexpectedSuccesses")]
        with lock:
            times[name] = seconds
            if bad:
                problems.append((name, bad, output))
            elif found and found[0][0] == "skipped":
                skipped.append((name, found[0][2]))
            mark = {"errors": "E", "failures": "F"}.get(bad[0][0], "U") if bad else \
                "s" if found and found[0][0] == "skipped" else "."
            if args.verbose:
                print(f"{mark} {seconds:6.1f}s  {name}", flush=True)
            else:
                print(mark, end="" if len(times) % 100 else f" {len(times)}/{len(tests)}\n", flush=True)

    def work(mine):
        try:
            while (item := queue.take()) is not None:
                try:
                    outcome = mine.run(item[0])
                finally:
                    queue.done(item[1])
                if not queue.stopped:
                    report(item[0], *outcome)
        finally:
            mine.end()

    threads = [threading.Thread(target=work, args=(each,)) for each in workers]
    for thread in threads:
        thread.start()
    interrupted = False
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        interrupted = True
        queue.stop()
        for each in workers:
            each.kill()
        for thread in threads:
            thread.join()

    print()
    titles = {"errors": "ERROR", "failures": "FAIL", "unexpectedSuccesses": "UNEXPECTED SUCCESS"}
    for name, bad, output in sorted(problems):
        for kind, test, text in bad:
            print("=" * 70, f"{titles[kind]}: {test}", "-" * 70, text, sep="\n")
        if output.strip():
            print("---- printed by", name, "----", output, sep="\n")
    for name, seconds in sorted(times.items(), key=lambda item: -item[1])[:args.slowest]:
        print(f"{seconds:6.1f}s  {name}")
    print("-" * 70)
    print(f"Ran {len(times)} of {len(tests)} tests in {time.monotonic() - start:.0f}s, "
          f"{len(workers)} at a time ({sum(times.values()):.0f}s one by one)")
    print(f"{'INTERRUPTED' if interrupted else 'FAILED' if problems else 'OK'} "
          f"(failed={len(problems)}, skipped={len(skipped)})")
    if problems:
        print("Failed:", *sorted(name for name, _, _ in problems), sep="\n  ")
    return 130 if interrupted else 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
