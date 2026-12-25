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
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
import paths  # noqa: E402,F401  (takes the user's settings out of the environment)

TEST_TIMEOUT = 300                      # for one test, before its worker is ended
LAST_TIMEOUT = 60                       # for a worker's last teardown
EXIT_TIMEOUT = 20                       # and for its process to end after it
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

# A worker writes one message a line: ["teardown", name, traceback] for each
# class's or module's teardown that failed, ["test", found, seconds] after each
# test, and ["end"] when the last teardown is done.

class Result(unittest.TestResult):
    """Reports a failed teardown at once and on its own: unittest runs it when
    the next test is due, which has nothing to do with it."""

    def __init__(self, send):
        super().__init__()
        self.send = send

    @staticmethod
    def is_teardown(test):
        return not isinstance(test, unittest.TestCase) and \
            str(test).startswith(("tearDownClass (", "tearDownModule ("))

    def addError(self, test, err):
        if self.is_teardown(test):
            self.send("teardown", str(test), self._exc_info_to_string(err, test))
        else:
            super().addError(test, err)

    def addSkip(self, test, reason):
        if not self.is_teardown(test):
            super().addSkip(test, reason)


class HandedOut(unittest.TestSuite):
    """A suite whose tests arrive one by one on a pipe. It is one suite, so
    unittest makes a class's or module's fixtures once for a run of its tests."""
    _cleanup = False                    # there is no list to take finished tests from

    def __init__(self, tests, requests, result):
        super().__init__()
        self.tests, self.requests, self.result = tests, requests, result

    def __iter__(self):
        lists = ("errors", "failures", "skipped", "expectedFailures", "unexpectedSuccesses")
        fixture = []                    # what a setup that did not work out reported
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
            self.result.send("test", found, time.monotonic() - start)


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
        def send(*message):
            out.write(json.dumps(message) + "\n")
            out.flush()
        result = Result(send)
        HandedOut(load(folder), lines, result).run(result)
        sys.stdout.flush()
        sys.stderr.flush()
        send("end")


# ---- the runner --------------------------------------------------------------

class Queue:
    """The tests still to run, and which groups have one running."""

    def __init__(self, tests):
        self.ready = threading.Condition()
        self.busy = set()
        self.stopped = False
        # Groups first, as they cannot catch up later; then the modules with
        # the most tests, so that the last to run are short ones.
        module = {name: type(test).__module__ for name, test in tests.items()}
        size = collections.Counter(module.values())
        self.waiting = sorted(
            ((name, group_of(test)) for name, test in tests.items()),
            key=lambda item: (item[1] is None, -size[module[item[0]]]))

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
    """One worker process, started again when a test takes it down. All but
    stop() is for the one thread that hands it tests."""

    def __init__(self, folder, timeout):
        self.folder, self.timeout = folder, timeout
        # Shared with the worker, position included: each write must go to the
        # end wherever output() last read.
        self.log = tempfile.TemporaryFile()
        fcntl.fcntl(self.log, fcntl.F_SETFL, fcntl.fcntl(self.log, fcntl.F_GETFL) | os.O_APPEND)
        self.shown = 0                  # how far the log has been read
        # Held to start, signal or reap the process: stop() comes from another
        # thread, and must neither miss one nor signal a number that is free.
        self.lock = threading.Lock()
        self.stopped = False
        self.process = None

    def start(self):
        """Whether it runs now: not once it was stopped."""
        with self.lock:
            if self.stopped:
                return False
            child_in, self.requests = os.pipe()
            self.results, child_out = os.pipe()
            self.unread = b""
            try:
                # A session of its own, to end it with everything its tests
                # started. Nothing to read on stdin: a test's programs must not
                # wait for a key.
                self.process = subprocess.Popen(
                    [sys.executable, "-I", str(Path(__file__).resolve()), "-s", self.folder,
                     "--worker", str(child_in), str(child_out)],
                    pass_fds=(child_in, child_out), stdin=subprocess.DEVNULL,
                    stdout=self.log, stderr=self.log, start_new_session=True)
            finally:
                os.close(child_in)
                os.close(child_out)
                if self.process is None:
                    os.close(self.requests)
                    os.close(self.results)
        return True

    def listen(self, last, seconds):
        """Its messages up to one of the kind LAST, and why that did not come:
        "late", "gone", "garbled", or None if it did."""
        messages, deadline = [], time.monotonic() + seconds
        poll = select.poll()
        poll.register(self.results, select.POLLIN)
        while True:
            line, whole, rest = self.unread.partition(b"\n")
            if whole:
                self.unread = rest
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if not isinstance(message, list) or not message:
                    return messages, "garbled"      # a test wrote to the pipe
                messages.append(message)
                if message[0] == last:
                    return messages, None
                continue
            if not poll.poll(max(0, deadline - time.monotonic()) * 1000):
                return messages, "late"
            data = os.read(self.results, 65536)
            if not data:                # what is unread now was cut short
                return messages, "gone"
            self.unread += data

    def run(self, name):
        """One test -> (what went wrong, seconds, the teardowns that failed,
        output), or None once stopped."""
        if self.process is None and not self.start():
            return None
        start = time.monotonic()
        try:
            os.write(self.requests, json.dumps(name).encode() + b"\n")
        except BrokenPipeError:
            pass                        # it is gone, as listen() finds
        messages, wrong = self.listen("test", self.timeout)
        if wrong is None:
            _, found, seconds = messages.pop()
        else:
            seconds = time.monotonic() - start
            if wrong != "gone":
                self.kill()
            more, _, status = self.end()
            messages += more
            why = {"late": f"no result after {self.timeout} seconds",
                   "garbled": "its result could not be read",
                   "gone": f"the test process ended with status {status}"}[wrong]
            found = [["errors", name, why + "\n"]]
        return found, seconds, self.teardowns(messages), self.output()

    def finish(self):
        """Let it do its last teardown. -> (the teardowns that failed, output)"""
        if self.process is None:
            return [], ""
        messages, wrong, status = self.end()
        failed = self.teardowns(messages)
        if wrong:
            failed.append(("a worker's last teardown",
                           f"not done after {LAST_TIMEOUT} seconds\n" if wrong == "late"
                           else f"the process ended with status {status}\n"))
        return failed, self.output()

    @staticmethod
    def teardowns(messages):
        return [tuple(message[1:]) for message in messages if message[0] == "teardown"]

    def output(self):
        """What was printed since the last call."""
        self.log.seek(self.shown)
        output = self.log.read()
        self.shown += len(output)
        return output.decode("utf-8", "replace")

    def kill(self):
        with self.lock:
            if self.process is not None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except OSError:
                    pass

    def stop(self):
        """End it for good, from any thread."""
        with self.lock:
            self.stopped = True
        self.kill()

    def end(self):
        """No more tests: wait for its last teardown, and end what is left.
        -> (messages, why they are not complete, its status)"""
        os.close(self.requests)
        messages, wrong = self.listen("end", LAST_TIMEOUT)
        os.close(self.results)
        deadline = time.monotonic() + (0 if wrong == "late" else EXIT_TIMEOUT)
        while time.monotonic() < deadline and not os.waitid(
                os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG):
            time.sleep(0.02)
        # Its group goes before it is reaped: after that, the number could
        # already be that of some other process.
        self.kill()
        with self.lock:
            status = self.process.wait()
            self.process = None
        return messages, wrong, status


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
    parser.add_argument("--timeout", type=int, default=TEST_TIMEOUT, metavar="SECONDS",
                        help="for one test, before it counts as failed (default: %(default)s)")
    parser.add_argument("--worker", nargs=2, type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        worker(args.folder, *args.worker)
        return 0
    if args.jobs < 1:
        parser.error("--jobs needs 1 or more")
    if args.timeout < 1:
        parser.error("--timeout needs 1 or more")
    if args.slowest < 0:
        parser.error("--slowest needs 0 or more")

    tests = {name: test for name, test in load(args.folder).items()
             if not args.patterns or any(text in name for text in args.patterns)}
    if not tests:
        print("no tests match", file=sys.stderr)
        return 5
    queue, lock = Queue(tests), threading.Lock()
    problems, skipped, times = [], [], {}
    workers = [Worker(args.folder, args.timeout) for _ in range(min(args.jobs, len(tests)))]
    start = time.monotonic()

    def report(name, found, seconds, teardowns, output):
        report_teardowns(teardowns, output)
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

    def report_teardowns(teardowns, output):
        with lock:
            problems.extend((name, [("errors", name, text)], output) for name, text in teardowns)

    def work(mine):
        try:
            while (item := queue.take()) is not None:
                try:
                    outcome = mine.run(item[0])
                finally:
                    queue.done(item[1])
                if outcome is None or queue.stopped:
                    break
                report(item[0], *outcome)
            last = mine.finish()
            if not queue.stopped:
                report_teardowns(*last)
        except Exception:
            # The other workers go on; this one's test is listed as not run.
            report_teardowns([("the test runner", traceback.format_exc())], "")
        finally:
            mine.stop()

    threads = [threading.Thread(target=work, args=(each,)) for each in workers]
    interrupted = False
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        interrupted = True
        queue.stop()
        for each in workers:
            each.stop()
        for thread in threads:
            if thread.ident is not None:
                thread.join()

    missing = [] if interrupted else sorted(set(tests) - set(times))
    print()
    titles = {"errors": "ERROR", "failures": "FAIL", "unexpectedSuccesses": "UNEXPECTED SUCCESS"}
    for name, bad, output in sorted(problems, key=lambda problem: problem[0]):
        for kind, test, text in bad:
            print("=" * 70, f"{titles[kind]}: {test}", "-" * 70, text, sep="\n")
        if output.strip():
            print("---- printed by", name, "----", output, sep="\n")
    for name, seconds in sorted(times.items(), key=lambda item: -item[1])[:args.slowest]:
        print(f"{seconds:6.1f}s  {name}")
    print("-" * 70)
    print(f"Ran {len(times)} of {len(tests)} tests in {time.monotonic() - start:.0f}s, "
          f"{len(workers)} at a time ({sum(times.values()):.0f}s one by one)")
    print(f"{'INTERRUPTED' if interrupted else 'FAILED' if problems or missing else 'OK'} "
          f"(failed={len(problems)}, skipped={len(skipped)})")
    if problems:
        print("Failed:", *sorted(name for name, _, _ in problems), sep="\n  ")
    if missing:
        print("Not run:", *missing, sep="\n  ")
    return 130 if interrupted else 1 if problems or missing else 0


if __name__ == "__main__":
    sys.exit(main())
