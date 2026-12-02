"""The circuit breaker: which calls it counts, when it opens, and its trial call."""

import threading
import time
import unittest
from typing import Any

from fake_lexq import FakeLexq, after, client_for, closed_port, decision, error, hang, json_answer, raw

import lexq
from lexq import _contract
from lexq._breaker import Breaker


class Clock:
    """Stands in for time.monotonic for the breaker's cool-down."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def breaking(fake: "FakeLexq | str", clock: Clock, **options: Any) -> lexq.LexqClient:
    client = client_for(fake, **options)
    breaker = client._breaker  # type: ignore[attr-defined]
    client._breaker = Breaker(breaker._threshold, breaker._cooldown, clock)  # type: ignore[attr-defined]
    client._sleep = lambda seconds: None  # type: ignore[attr-defined]
    return client


def call(client: lexq.LexqClient, facts: Any = None, **options: Any) -> Any:
    return client.execute("g", {} if facts is None else facts, fallback=lambda e: e, **options)


class BreakerTest(unittest.TestCase):
    def test_the_breaker_is_on_by_default_and_opens_at_its_threshold_so_calls_skip_the_network(self) -> None:
        self.assertEqual((_contract.BREAKER_THRESHOLD, _contract.BREAKER_COOLDOWN_MS), (5, 10000))
        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, Clock(), retries=False)
            for _ in range(5):
                self.assertEqual(call(client).error.reason, "response")
            skipped = call(client, idempotency_key="key-6")
        self.assertEqual(len(fake.received), 5)
        self.assertEqual(skipped.error.reason, "breaker_open")
        self.assertEqual(str(skipped.error), "The circuit breaker is open, so the call did not reach LexQ")
        self.assertEqual((skipped.error.attempts, skipped.error.idempotency_key), ((), "key-6"))

    def test_the_breaker_counts_calls_not_attempts(self) -> None:
        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, Clock())
            for _ in range(4):
                call(client)
            self.assertEqual(len(fake.received), 16)
            self.assertEqual(call(client).error.reason, "response")
            self.assertEqual(call(client).error.reason, "breaker_open")

    def test_a_call_that_ends_with_the_deadline_a_timeout_a_failed_connection_or_a_5xx_adds_one(self) -> None:
        with FakeLexq(hang()) as hanging, FakeLexq(error(500, "C-004")) as e500, FakeLexq(
            error(501, "X-1")
        ) as e501, FakeLexq(error(503, "C-004")) as e503:
            cases: dict[str, tuple[Any, dict[str, Any], str]] = {
                "deadline": (hanging, {"deadline": 0.1}, "deadline"),
                "timeout": (hanging, {"attempt_timeout": 0.05, "deadline": 5}, "timeout"),
                "connection": (closed_port(), {}, "connection"),
                "500": (e500, {}, "response"),
                "501": (e501, {}, "response"),
                "503": (e503, {}, "response"),
            }
            for name, (fake, options, reason) in cases.items():
                with self.subTest(name):
                    client = breaking(fake, Clock(), breaker_threshold=1, **options)
                    self.assertEqual(call(client).error.reason, reason)
                    self.assertEqual(call(client).error.reason, "breaker_open")

    def test_a_call_with_an_answer_the_breaker_does_not_count_resets_the_count(self) -> None:
        resets = {
            "decision": decision(),
            "4xx": error(400, "P-015"),
            "5xx with P-003": error(500, "P-003"),
            "429": error(429, "C-007"),
            "302": raw(302, b"", {"Location": "/x"}),
            "200 ERROR": json_answer(200, {"result": "ERROR"}),
            "600": json_answer(600, {"result": "ERROR"}),
        }
        for name, answer in resets.items():
            with self.subTest(name), FakeLexq(*[error(503, "C-004")] * 4, answer, *[error(503, "C-004")] * 4, decision()) as fake:
                client = breaking(fake, Clock(), retries=False)
                endings = [call(client) for _ in range(10)]
                # Four counted calls, one reset, and four more stay under the threshold of five.
                self.assertEqual([e.source for e in endings][-1], "lexq")
                self.assertNotIn("breaker_open", [e.error.reason for e in endings if e.source == "fallback"])

    def test_a_call_that_sends_nothing_leaves_the_count_alone(self) -> None:
        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, Clock(), retries=False)
            for _ in range(4):
                call(client)
            self.assertEqual(call(client, {"n": float("nan")}).error.reason, "invalid_input")
            self.assertEqual(call(client, idempotency_key="").error.reason, "invalid_input")
            self.assertEqual(call(client).error.reason, "response")
            self.assertEqual(call(client).error.reason, "breaker_open")
            # Input the client refuses is refused before the breaker is asked.
            self.assertEqual(call(client, {"n": float("nan")}).error.reason, "invalid_input")

    def test_after_the_cool_down_one_trial_goes_through_with_its_retries_while_other_calls_get_the_fallback(self) -> None:
        clock = Clock()
        trial_started = threading.Event()

        def slow_decision(handler: Any) -> None:
            trial_started.set()
            time.sleep(0.3)
            decision()(handler)

        with FakeLexq(*[error(503, "C-004")] * 5, error(503, "C-004"), slow_decision, decision()) as fake:
            client = breaking(fake, clock, retries=False)
            for _ in range(5):
                call(client)
            clock.now += 10 - 1e-6
            self.assertEqual(call(client).error.reason, "breaker_open")
            clock.now += 1e-6
            results: list[Any] = []
            trial = threading.Thread(target=lambda: results.append(call(client, retries=True)))
            trial.start()
            trial_started.wait(5)
            self.assertEqual(call(client).error.reason, "breaker_open")
            trial.join()
            self.assertEqual(results[0].source, "lexq")
            self.assertEqual(call(client).source, "lexq")
        self.assertEqual(len(fake.received), 8)

    def test_a_trial_that_gets_a_decision_closes_the_breaker(self) -> None:
        clock = Clock()
        with FakeLexq(*[error(503, "C-004")] * 5, decision(), error(503, "C-004")) as fake:
            client = breaking(fake, clock, retries=False)
            for _ in range(5):
                call(client)
            clock.now += 10
            self.assertEqual(call(client).source, "lexq")
            # Closed, a failure adds one to the count. Had the trial left the breaker open, the
            # first failure would be a trial that opens it again.
            self.assertEqual(call(client).error.reason, "response")
            self.assertEqual(call(client).error.reason, "response")

    def test_a_call_whose_deadline_runs_out_before_its_first_attempt_leaves_the_count_alone(self) -> None:
        # A deadline of 1e-300 seconds adds nothing to time.monotonic(), so it has run out before
        # the first attempt.
        clock = Clock()
        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, clock, retries=False, breaker_threshold=2)
            self.assertEqual(call(client).error.reason, "response")
            nothing_sent = call(client, deadline=1e-300).error
            self.assertEqual((nothing_sent.reason, nothing_sent.attempts), ("deadline", ()))
            # The count stays at one, so the next counted call opens the breaker.
            self.assertEqual(call(client).error.reason, "response")
            self.assertEqual(call(client).error.reason, "breaker_open")
            # A trial that sends nothing leaves the trial to the next call.
            clock.now += 10
            self.assertEqual(call(client, deadline=1e-300).error.reason, "deadline")
            self.assertEqual(call(client).error.reason, "response")
        self.assertEqual(len(fake.received), 3)

    def test_a_trial_that_gets_an_answer_that_does_not_count_closes_the_breaker(self) -> None:
        clock = Clock()
        with FakeLexq(*[error(503, "C-004")] * 5, error(400, "P-015"), error(503, "C-004")) as fake:
            client = breaking(fake, clock, retries=False)
            for _ in range(5):
                call(client)
            clock.now += 10
            self.assertEqual(call(client).error.status, 400)
            # Closed, a failure adds one to the count. A trial that had opened the breaker again
            # would send the next call to the fallback.
            self.assertEqual(call(client).error.reason, "response")
            self.assertEqual(call(client).error.reason, "response")

    def test_a_call_that_is_not_the_trial_does_not_close_an_open_breaker(self) -> None:
        clock = Clock()
        release = threading.Event()

        def slow_decision(handler: Any) -> None:
            release.wait(5)
            decision()(handler)

        with FakeLexq(slow_decision, *[error(503, "C-004")] * 5, decision()) as fake:
            client = breaking(fake, clock, retries=False)
            slow: list[Any] = []
            first = threading.Thread(target=lambda: slow.append(call(client)))
            first.start()
            while not fake.received:
                time.sleep(0.01)
            for _ in range(5):
                call(client)
            release.set()
            first.join()
            self.assertEqual(slow[0].source, "lexq")
            # The breaker opened while that call was out, and its decision leaves it open.
            after = call(client)
            self.assertEqual(after.source, "fallback")
            self.assertEqual(after.error.reason, "breaker_open")

    def test_a_trial_that_fails_opens_the_breaker_again_and_a_call_that_fails_before_sending_leaves_the_trial_to_the_next(self) -> None:
        clock = Clock()
        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, clock, retries=False)
            for _ in range(5):
                call(client)
            clock.now += 10
            self.assertEqual(call(client, {"n": float("nan")}).error.reason, "invalid_input")
            self.assertEqual(call(client).error.reason, "response")
            self.assertEqual(call(client).error.reason, "breaker_open")
            clock.now += 10
            self.assertEqual(call(client).error.reason, "response")
        self.assertEqual(len(fake.received), 7)

    def test_an_interrupted_trial_frees_the_trial_for_a_later_call_and_leaves_the_count_alone(self) -> None:
        clock = Clock()
        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, clock)
            for _ in range(5):
                call(client, retries=False)

            def interrupt(seconds: float) -> None:
                raise KeyboardInterrupt

            clock.now += 10
            client._sleep = interrupt  # type: ignore[attr-defined]
            with self.assertRaises(KeyboardInterrupt):
                call(client)
            client._sleep = lambda seconds: None  # type: ignore[attr-defined]
            self.assertEqual(call(client, retries=False).error.reason, "response")
            self.assertEqual(call(client, retries=False).error.reason, "breaker_open")

    def test_an_interrupted_call_leaves_the_count_alone(self) -> None:
        def interrupt(seconds: float) -> None:
            raise KeyboardInterrupt

        with FakeLexq(error(503, "C-004")) as fake:
            client = breaking(fake, Clock())
            for _ in range(4):
                call(client, retries=False)
            client._sleep = interrupt  # type: ignore[attr-defined]
            with self.assertRaises(KeyboardInterrupt):
                call(client)
            # Four counted calls before the interrupted one, and the fifth opens the breaker.
            self.assertEqual(call(client, retries=False).error.reason, "response")
            self.assertEqual(call(client, retries=False).error.reason, "breaker_open")

    def test_each_client_has_its_own_breaker(self) -> None:
        # Both breakers are the ones the constructor made.
        with FakeLexq(error(503, "C-004")) as fake:
            first = client_for(fake, retries=False)
            second = client_for(fake, retries=False)
            for _ in range(5):
                call(first)
            self.assertEqual(call(first).error.reason, "breaker_open")
            self.assertEqual(call(second).error.reason, "response")

    def test_the_client_can_turn_the_breaker_off(self) -> None:
        with FakeLexq(error(503, "C-004")) as fake:
            client = client_for(fake, retries=False, breaker=False)
            reasons = {call(client).error.reason for _ in range(8)}
        self.assertEqual(reasons, {"response"})
        self.assertEqual(len(fake.received), 8)

    def test_a_threshold_below_one_or_of_the_wrong_type_raises(self) -> None:
        for value in (0, -1):
            with self.subTest(value=value), self.assertRaises(ValueError):
                lexq.LexqClient("k", breaker_threshold=value)
        for value in (True, 1.5, "5", None):
            with self.subTest(value=value), self.assertRaises(TypeError):
                lexq.LexqClient("k", breaker_threshold=value)  # type: ignore[arg-type]
        for name in ("breaker", "retries"):
            with self.subTest(name=name), self.assertRaises(TypeError):
                lexq.LexqClient("k", **{name: 1})


if __name__ == "__main__":
    unittest.main()
