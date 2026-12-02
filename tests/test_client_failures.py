"""Failures of the machine and the network the client runs on, which reach the fallback like any
other, and what a child process that forks from a busy client starts with."""

import errno
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from fake_lexq import FakeLexq, client_for, closed_port, decision

import lexq
from lexq import _http


def failure(base_url: str, **options: Any) -> lexq.LexqError:
    result = client_for(base_url, retries=False, **options).execute("g", {}, fallback=lambda e: e)
    assert isinstance(result, lexq.FallbackResult), result
    return result.error


class FailuresTest(unittest.TestCase):
    def test_a_process_out_of_file_descriptors_reaches_the_fallback(self) -> None:
        base_url = closed_port()
        with mock.patch("socket.socket", side_effect=OSError(24, "Too many open files")):
            caught = failure(base_url)
        self.assertEqual((caught.reason, str(caught)), ("connection", "Could not reach LexQ: OSError"))

    def test_a_process_that_cannot_start_a_thread_reaches_the_fallback(self) -> None:
        # A host name, not an address, so that resolving it needs a worker thread. More calls than
        # there are slots for lookups, so that a slot a failed start kept would show.
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            caught = [failure("http://localhost:9", deadline=0.5) for _ in range(17)]
        self.assertEqual({(c.reason, str(c)) for c in caught}, {("connection", "Could not reach LexQ: RuntimeError")})

    def test_no_more_than_16_lookups_run_at_once(self) -> None:
        release = threading.Event()
        lock = threading.Lock()
        running = [0]
        most = [0]

        def hanging(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("flags") == socket.AI_NUMERICHOST:
                raise socket.gaierror("not a numeric host")
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            release.wait(10)
            with lock:
                running[0] -= 1
            raise socket.gaierror("given up")

        outcomes: list[str] = []

        def resolve() -> None:
            try:
                _http._resolve("localhost", 9, time.monotonic() + 0.5)
            except _http.TimedOut:
                outcomes.append("timed out")

        with mock.patch("socket.getaddrinfo", hanging):
            callers = [threading.Thread(target=resolve) for _ in range(24)]
            for caller in callers:
                caller.start()
            # A caller that waits for a slot past its deadline is still running here.
            until = time.monotonic() + 3
            for caller in callers:
                caller.join(max(0.0, until - time.monotonic()))
            stuck = sum(caller.is_alive() for caller in callers)
            release.set()
            for caller in callers:
                caller.join()
            # Every worker gives its slot back before the next test resolves a name.
            deadline = time.monotonic() + 5
            while running[0] and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(stuck, 0)
        self.assertEqual(outcomes, ["timed out"] * 24)
        # Fewer when a worker of another test still holds a slot.
        self.assertLessEqual(most[0], 16)
        self.assertGreater(most[0], 0)

    def test_a_host_with_several_addresses_is_tried_at_each_until_one_connects(self) -> None:
        refused_port = int(closed_port().rsplit(":", 1)[1])
        with FakeLexq(decision()) as fake:
            port = int(fake.base_url.rsplit(":", 1)[1])

            def two(*args: Any, **kwargs: Any) -> Any:
                if kwargs.get("flags") == socket.AI_NUMERICHOST:
                    raise socket.gaierror("not a numeric host")
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", refused_port)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
                ]

            with mock.patch("socket.getaddrinfo", two):
                result = client_for(f"http://localhost:{port}", retries=False).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(result.source, "lexq")

    def test_an_address_the_system_gives_up_on_before_the_deadline_is_a_failed_connection(self) -> None:
        # The system raises TimeoutError with ETIMEDOUT when it gives up on a connection, which can
        # come before the deadline. That address failed, and the next one is tried.
        refused_port = int(closed_port().rsplit(":", 1)[1])

        class GivesUp(socket.socket):
            def connect(self, address: Any) -> None:
                if address[1] == refused_port:
                    raise TimeoutError(errno.ETIMEDOUT, "Operation timed out")
                super().connect(address)

        with FakeLexq(decision()) as fake, mock.patch("socket.socket", GivesUp):
            port = int(fake.base_url.rsplit(":", 1)[1])

            def two(*args: Any, **kwargs: Any) -> Any:
                if kwargs.get("flags") == socket.AI_NUMERICHOST:
                    raise socket.gaierror("not a numeric host")
                return [
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", refused_port)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
                ]

            with mock.patch("socket.getaddrinfo", two):
                both = client_for(f"http://localhost:{port}", retries=False).execute("g", {}, fallback=lambda e: e)
            alone = client_for(f"http://127.0.0.1:{refused_port}", retries=False).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(both.source, "lexq")
        self.assertEqual((alone.error.reason, str(alone.error)), ("connection", "Could not reach LexQ: TimeoutError"))

    def test_where_daemon_threads_are_refused_a_name_is_resolved_in_an_ordinary_thread(self) -> None:
        # As in an isolated subinterpreter. Only the client's resolver is refused, so that the fake
        # LexQ keeps its own threads.
        start = threading.Thread.start

        def refuse_daemons(thread: threading.Thread) -> None:
            if thread.daemon and thread.name == "lexq-resolve":
                raise RuntimeError("daemon threads are disabled in this (sub)interpreter")
            start(thread)

        with FakeLexq(decision()) as fake:
            port = int(fake.base_url.rsplit(":", 1)[1])
            with mock.patch.object(threading.Thread, "start", refuse_daemons):
                result = client_for(f"http://localhost:{port}", retries=False).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(result.source, "lexq")

    @unittest.skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_a_child_process_can_resolve_a_name_after_a_fork_during_16_lookups(self) -> None:
        # The script starts in this process's working directory, so that a relative PYTHONPATH
        # finds the same lexq. The child it forks exits with 0 when it resolved a name, and 3
        # when it ran out of time.
        result = subprocess.run([sys.executable, "-c", FORK], capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "child exited with 0"), result.stderr)

    @unittest.skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_a_child_process_frees_a_trial_and_a_breaker_lock_that_other_threads_held_at_the_fork(self) -> None:
        # The child it forks exits with 0 when its next call after the cool-down got a decision,
        # 3 when its call ended with the fallback, and -14 when the call never ended.
        folder = str(Path(__file__).parent)
        result = subprocess.run([sys.executable, "-c", FORK_BREAKER, folder], capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "child exited with 0"), result.stderr)


# Holds all 16 slots with lookups that hang, forks, and has the child resolve a name.
FORK = """
import os, socket, threading, time, warnings
from unittest import mock
from lexq import _http

warnings.simplefilter("ignore", DeprecationWarning)
release = threading.Event()

def hanging(*args, **kwargs):
    if kwargs.get("flags") == socket.AI_NUMERICHOST:
        raise socket.gaierror("not a numeric host")
    release.wait(10)
    raise socket.gaierror("given up")

def quick(*args, **kwargs):
    if kwargs.get("flags") == socket.AI_NUMERICHOST:
        raise socket.gaierror("not a numeric host")
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9))]

def resolve():
    try:
        _http._resolve("localhost", 9, time.monotonic() + 0.5)
    except _http.TimedOut:
        pass

with mock.patch("socket.getaddrinfo", hanging):
    callers = [threading.Thread(target=resolve) for _ in range(16)]
    for caller in callers:
        caller.start()
    time.sleep(0.2)
    pid = os.fork()
    if pid == 0:
        with mock.patch("socket.getaddrinfo", quick):
            try:
                _http._resolve("localhost", 9, time.monotonic() + 1)
            except _http.TimedOut:
                os._exit(3)
        os._exit(0)
    _, status = os.waitpid(pid, 0)
    release.set()
    for caller in callers:
        caller.join()
print("child exited with", os.waitstatus_to_exitcode(status))
"""

# Opens a breaker, starts a trial that hangs, holds the breaker's lock in another thread, forks,
# and has the child call again after the cool-down. The child's alarm ends a call that hangs.
FORK_BREAKER = """
import os, signal, sys, threading, time, warnings
sys.path.insert(0, sys.argv[1])
from fake_lexq import FakeLexq, client_for, decision, error, hang

warnings.simplefilter("ignore", DeprecationWarning)
with FakeLexq(error(503, "C-004"), hang(), decision()) as fake:
    client = client_for(fake, retries=False, breaker_threshold=1, breaker_cooldown=0.2)
    client.execute("g", {}, fallback=lambda e: e)
    time.sleep(0.3)
    trial = threading.Thread(target=lambda: client.execute("g", {}, fallback=lambda e: e, deadline=1))
    trial.start()
    while len(fake.received) < 2:
        time.sleep(0.01)
    held = threading.Event()
    release = threading.Event()

    def hold():
        with client._breaker._lock:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    pid = os.fork()
    if pid == 0:
        signal.alarm(5)
        time.sleep(0.3)
        result = client.execute("g", {}, fallback=lambda e: e, deadline=2)
        os._exit(0 if result.source == "lexq" else 3)
    release.set()
    _, status = os.waitpid(pid, 0)
    holder.join()
    trial.join()
print("child exited with", os.waitstatus_to_exitcode(status))
"""


if __name__ == "__main__":
    unittest.main()
