"""The deadline of a call and the timeout of each attempt."""

import math
import socket
import threading
import time
import unittest
from typing import Any
from unittest import mock

from fake_lexq import API_KEY, FakeLexq, after, client_for, closed_port, decision, error, hang, trickle

import lexq
from lexq import _contract

# How far past its limit a call may end on a busy machine.
SLACK = 0.5


class SlowPeer(socket.socket):
    """A socket whose peer takes connect_seconds to accept the connection and 0.1 seconds to take
    each KiB sent, and that keeps to the timeout set on it, as a real socket does."""

    connect_seconds = 0.0

    def _wait(self, seconds: float) -> None:
        timeout = self.gettimeout()
        if timeout is not None and timeout < seconds:
            time.sleep(timeout)
            raise TimeoutError("timed out")
        time.sleep(seconds)

    def connect(self, address: Any) -> None:
        self._wait(self.connect_seconds)
        super().connect(address)

    def send(self, data: Any, *args: Any) -> int:
        self._wait(0.1)
        return super().send(bytes(data[:1024]), *args)


def timed(fake: "FakeLexq | str", **options: Any) -> tuple[Any, float]:
    deadline = options.pop("call_deadline", None)
    client = client_for(fake, **options)
    started = time.monotonic()
    result = client.execute("g", {}, fallback=lambda e: e, deadline=deadline)
    return result, time.monotonic() - started


class DeadlineTest(unittest.TestCase):
    def test_the_defaults_are_the_specifications(self) -> None:
        client = lexq.LexqClient(API_KEY)
        self.assertEqual(client._deadline, 15.0)  # type: ignore[attr-defined]
        self.assertEqual(client._attempt_timeout, 10.0)  # type: ignore[attr-defined]
        self.assertEqual(client._deadline, _contract.DEADLINE_MS / 1000)  # type: ignore[attr-defined]
        self.assertEqual(client._attempt_timeout, _contract.ATTEMPT_TIMEOUT_MS / 1000)  # type: ignore[attr-defined]
        self.assertTrue(client._retries)  # type: ignore[attr-defined]
        self.assertEqual(_contract.MAX_ATTEMPTS, 4)
        self.assertEqual(_contract.MAX_RESPONSE_BYTES, 16 * 1024 * 1024)

    def test_a_calls_deadline_replaces_the_clients(self) -> None:
        with FakeLexq(hang()) as fake:
            result, took = timed(fake, deadline=5, call_deadline=0.3)
        self.assertEqual(result.error.reason, "deadline")
        self.assertEqual(str(result.error), "LexQ did not answer within the 300 ms deadline")
        self.assertLess(took, 0.3 + SLACK)

    def test_neither_the_client_nor_a_call_can_turn_the_deadline_off(self) -> None:
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            # A day is the most the client takes.
            lexq.LexqClient(API_KEY, deadline=86_400, attempt_timeout=86_400, breaker_cooldown=86_400)
            for value in (0, -1, math.inf, math.nan, 10**400, 86_400.001, 10**10):
                with self.subTest(value=value):
                    with self.assertRaises(ValueError):
                        lexq.LexqClient(API_KEY, deadline=value)
                    with self.assertRaises(ValueError):
                        client.execute("g", {}, fallback=lambda e: e, deadline=value)
            for value in (None, True, "1", object()):
                with self.subTest(value=value):
                    with self.assertRaises(TypeError):
                        lexq.LexqClient(API_KEY, deadline=value)  # type: ignore[arg-type]
            for value in (True, "1"):
                with self.subTest(value=value), self.assertRaises(TypeError):
                    client.execute("g", {}, fallback=lambda e: e, deadline=value)  # type: ignore[arg-type]
            for name in ("attempt_timeout", "breaker_cooldown"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    lexq.LexqClient(API_KEY, **{name: 0})
        self.assertEqual(fake.received, [])

    def test_the_deadline_covers_every_attempt_and_every_wait_between_them(self) -> None:
        with FakeLexq(hang()) as fake:
            # The first attempt times out at 0.2 s, the wait ends at 0.25 s, and the deadline cuts
            # the second attempt to the 0.1 s left.
            result, took = timed(fake, attempt_timeout=0.2, deadline=0.35)
        self.assertEqual(result.error.reason, "deadline")
        self.assertEqual([a.outcome for a in result.error.attempts], ["timeout", "timeout"])
        self.assertGreaterEqual(took, 0.35)
        self.assertLess(took, 0.35 + SLACK)

    def test_each_attempt_has_its_own_timeout_so_an_attempt_that_hangs_leaves_time_for_another(self) -> None:
        with FakeLexq(hang(), decision()) as fake:
            result, took = timed(fake, attempt_timeout=0.2, deadline=5)
        self.assertEqual(result.source, "lexq")
        self.assertLess(took, 0.2 + 0.1 + SLACK)

    def test_an_attempts_timeout_is_cut_to_the_time_left_before_the_deadline(self) -> None:
        with FakeLexq(hang()) as fake:
            result, took = timed(fake, attempt_timeout=10, deadline=0.3)
        self.assertEqual(result.error.reason, "deadline")
        self.assertEqual([a.outcome for a in result.error.attempts], ["timeout"])
        self.assertLess(took, 0.3 + SLACK)

    def test_with_retries_off_the_one_attempt_has_the_whole_deadline(self) -> None:
        with FakeLexq(after(0.3, decision())) as fake:
            result, took = timed(fake, attempt_timeout=0.1, deadline=2, retries=False)
        self.assertEqual(result.source, "lexq")
        self.assertEqual(len(fake.received), 1)

    def test_an_attempts_timeout_covers_the_whole_body_up_to_its_last_byte(self) -> None:
        with FakeLexq(trickle(0.05)) as fake:
            result, took = timed(fake, deadline=0.5, retries=False)
        self.assertEqual(result.error.reason, "deadline")
        self.assertLess(took, 0.5 + SLACK)

    def test_a_call_whose_last_attempt_timed_out_before_the_deadline_ends_with_timeout(self) -> None:
        with FakeLexq(hang()) as fake:
            result, took = timed(fake, attempt_timeout=0.1, deadline=10)
        self.assertEqual(result.error.reason, "timeout")
        self.assertEqual(str(result.error), "LexQ did not answer within the 100 ms attempt timeout")
        self.assertEqual([a.outcome for a in result.error.attempts], ["timeout"] * _contract.MAX_ATTEMPTS)
        self.assertIsNone(result.error.status)

    def test_the_deadline_covers_the_attempts_to_reach_lexq_not_the_fallback(self) -> None:
        def slow(error: lexq.LexqError) -> str:
            time.sleep(0.3)
            return "own value"

        with FakeLexq(decision(status=500)) as fake:
            result = client_for(fake, deadline=0.2, retries=False).execute("g", {}, fallback=slow)
        self.assertEqual(result.value, "own value")

    def test_resolving_the_host_name_counts_against_the_deadline(self) -> None:
        resolving = threading.Event()

        def slow_lookup(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("flags") == socket.AI_NUMERICHOST:
                raise socket.gaierror("not a numeric host")
            resolving.set()
            time.sleep(3)
            raise socket.gaierror("too late")

        with mock.patch("socket.getaddrinfo", slow_lookup):
            result, took = timed("http://localhost:9", deadline=0.3, retries=False)
        self.assertTrue(resolving.is_set())
        self.assertEqual(result.error.reason, "deadline")
        self.assertLess(took, 0.3 + SLACK)

    def test_a_wait_between_attempts_counts_against_the_deadline(self) -> None:
        # The first wait, the one second that Retry-After asks for, fits in the deadline. Another
        # would not, so the call ends after two attempts.
        with FakeLexq(error(429, "C-007", headers={"Retry-After": "1"})) as fake:
            result, took = timed(fake, deadline=1.5)
        self.assertEqual(len(result.error.attempts), 2)
        self.assertLess(took, 1.5 + SLACK)

    def test_each_attempt_records_how_long_it_took(self) -> None:
        with FakeLexq(after(0.2, error(503, "C-004"))) as fake:
            result, took = timed(fake, retries=False)
        (attempt,) = result.error.attempts
        self.assertGreaterEqual(attempt.duration, 0.2)
        self.assertLessEqual(attempt.duration, took)

    def test_a_connection_that_takes_longer_than_the_deadline_to_open_ends_at_the_deadline(self) -> None:
        class SlowConnect(SlowPeer):
            connect_seconds = 5.0

        base_url = closed_port()
        with mock.patch("socket.socket", SlowConnect):
            result, took = timed(base_url, deadline=0.5, retries=False)
        self.assertEqual(result.error.reason, "deadline")
        self.assertLess(took, 0.5 + SLACK)

    def test_a_body_that_goes_out_slower_than_the_deadline_allows_ends_at_the_deadline(self) -> None:
        # 64 KiB at 1 KiB every 0.1 seconds would take 6.4 seconds.
        with FakeLexq(decision()) as fake, mock.patch("socket.socket", SlowPeer):
            client = client_for(fake, retries=False)
            started = time.monotonic()
            result = client.execute("g", {"pad": "x" * 65_536}, fallback=lambda e: e, deadline=1)
            took = time.monotonic() - started
        self.assertEqual(result.error.reason, "deadline")
        self.assertLess(took, 1 + SLACK)


if __name__ == "__main__":
    unittest.main()
