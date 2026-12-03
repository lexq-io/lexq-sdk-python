"""Which failures the client sends again, after which wait, and with what."""

import email.utils
import json
import time
import unittest
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from fake_lexq import FakeLexq, client_for, closed_port, decision, drop, error, hang, json_answer, raw

import lexq
from lexq import _contract, _retry


class Waits:
    """Stands in for time.sleep and records each wait instead of sleeping."""

    def __init__(self) -> None:
        self.seconds: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)


def calling(fake: "FakeLexq | str", *, draw: str = "low", key: str | None = None, **options: Any) -> tuple[Any, Waits]:
    client = client_for(fake, **options)
    waits = Waits()
    client._sleep = waits  # type: ignore[attr-defined]
    if draw == "high":
        client._uniform = lambda low, high: high  # type: ignore[attr-defined]
    result = client.execute("g", {"a": 1}, fallback=lambda e: e, idempotency_key=key)
    return result, waits


class Shifting(Mapping[str, int]):
    """A mapping that gives its keys in another order each time it is read, so that writing it
    twice gives two different bodies."""

    def __init__(self) -> None:
        self.reads = 0

    def __getitem__(self, key: str) -> int:
        return {"a": 1, "b": 2}[key]

    def __len__(self) -> int:
        return 2

    def __iter__(self) -> Iterator[str]:
        self.reads += 1
        return iter(("a", "b") if self.reads % 2 else ("b", "a"))


class RetryTest(unittest.TestCase):
    def test_every_attempt_of_a_call_sends_the_same_idempotency_key_and_the_same_bytes(self) -> None:
        with FakeLexq(error(503, "C-004"), error(502, "C-004"), decision()) as fake:
            client = client_for(fake)
            client._sleep = Waits()  # type: ignore[attr-defined]
            result = client.execute("g", {"amount": 1.50, "items": [1, 2], "shifting": Shifting()}, fallback=lambda e: e)
        self.assertEqual(result.source, "lexq")
        self.assertEqual(len(fake.received), 3)
        self.assertEqual(len({r.headers["idempotency-key"] for r in fake.received}), 1)
        self.assertEqual(len({r.body for r in fake.received}), 1)

    def test_without_a_key_the_client_makes_one_per_call_and_uses_it_for_every_attempt(self) -> None:
        with FakeLexq(error(503, "C-004"), decision()) as fake:
            client = client_for(fake)
            client._sleep = Waits()  # type: ignore[attr-defined]
            client.execute("g", {}, fallback=lambda e: e)
            client.execute("g", {}, fallback=lambda e: e)
        keys = [r.headers["idempotency-key"] for r in fake.received]
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])
        for key in keys:
            self.assertEqual(str(uuid.UUID(key)), key)

    def test_a_key_the_client_makes_reaches_the_fallbacks_error_so_the_call_can_be_repeated_with_it(self) -> None:
        with FakeLexq(error(400, "P-015")) as fake:
            result, _ = calling(fake)
        self.assertEqual(result.error.idempotency_key, fake.received[0].headers["idempotency-key"])

    def test_a_callers_key_is_sent_unchanged_even_past_the_255_characters_lexq_accepts(self) -> None:
        key = "k" * 300 + " inner space " + "k"
        with FakeLexq(error(400, "I-003", "Idempotency key too long.")) as fake:
            result, _ = calling(fake, key=key)
        self.assertEqual(fake.received[0].headers["idempotency-key"], key)
        self.assertEqual((result.error.reason, result.error.error_code, result.error.idempotency_key), ("response", "I-003", key))

    def test_a_timeout_a_connection_that_breaks_and_502_503_and_504_are_retried(self) -> None:
        cases = {
            "timeout": hang(),
            "dropped": drop(),
            "502": error(502, "C-004"),
            "503": error(503, "C-004"),
            "504": error(504, "C-004"),
            "HTML 503": raw(503, b"<html>Service Unavailable</html>"),
        }
        for name, first in cases.items():
            with self.subTest(name), FakeLexq(first, decision()) as fake:
                result, waits = calling(fake, attempt_timeout=0.2)
                self.assertEqual(result.source, "lexq")
                self.assertEqual(len(fake.received), 2)
                self.assertEqual(waits.seconds, [0.05])

    def test_a_connection_that_fails_is_retried_once(self) -> None:
        result, waits = calling(closed_port())
        self.assertEqual(result.error.reason, "connection")
        self.assertEqual([a.outcome for a in result.error.attempts], ["connection", "connection"])
        self.assertEqual(waits.seconds, [0.05])

    def test_a_timeout_a_failed_connection_a_502_and_a_504_share_one_retry(self) -> None:
        # LexQ may have run each of these, so the second of them ends the call.
        cases = {
            "timeout, timeout": (hang(), hang()),
            "dropped, 502": (drop(), error(502, "C-004")),
            "502, 504": (error(502, "C-004"), error(504, "C-004")),
            "504, timeout": (error(504, "C-004"), hang()),
        }
        for name, (first, second) in cases.items():
            with self.subTest(name), FakeLexq(first, second, decision()) as fake:
                result, waits = calling(fake, attempt_timeout=0.2)
                self.assertEqual(result.source, "fallback")
                self.assertEqual(len(fake.received), 2)
                self.assertEqual(waits.seconds, [0.05])

    def test_a_503_a_429_and_i002_do_not_use_the_one_retry(self) -> None:
        cases = {
            "503": error(503, "C-004"),
            "429": error(429, "C-007"),
            "I-002": error(409, "I-002"),
            "I-002 with a 502": error(502, "I-002"),
        }
        for name, first in cases.items():
            # The one retry goes to the timeout after the first answer, and the 502 after that
            # ends the call.
            with self.subTest(name), FakeLexq(first, hang(), error(502, "C-004"), decision()) as fake:
                result, waits = calling(fake, attempt_timeout=0.2)
                self.assertEqual(result.source, "fallback")
                self.assertEqual([a.outcome for a in result.error.attempts], ["response", "timeout", "response"])
                self.assertEqual((result.error.status, len(fake.received)), (502, 3))
                self.assertEqual(waits.seconds[1:], [0.1])

    def test_the_backoff_after_each_failed_attempt_is_drawn_from_its_range(self) -> None:
        for draw, expected in (("low", [0.05, 0.1, 0.2]), ("high", [0.1, 0.2, 0.4])):
            with self.subTest(draw=draw), FakeLexq(error(503, "C-004")) as fake:
                _, waits = calling(fake, draw=draw)
                self.assertEqual(waits.seconds, expected)

    def test_a_409_with_i002_is_retried_after_a_longer_wait_than_a_backoff(self) -> None:
        for draw, wait in (("low", 1.0), ("high", 1.5)):
            with self.subTest(draw=draw), FakeLexq(error(409, "I-002"), decision()) as fake:
                result, waits = calling(fake, draw=draw)
                self.assertEqual(result.source, "lexq")
                self.assertEqual(waits.seconds, [wait])

    def test_a_429_is_retried_after_retry_after(self) -> None:
        for value, wait in (("1", 1.0), (" 2\t", 2.0), ("Thu, 01 Jan 1970 00:00:00 GMT", 0.0)):
            with self.subTest(value=value), FakeLexq(error(429, "C-007", headers={"Retry-After": value}), decision()) as fake:
                result, waits = calling(fake)
                self.assertEqual(result.source, "lexq")
                self.assertEqual(waits.seconds, [wait])
        # A date that is still to come is read against the time of day, so the wait is what is
        # left until then.
        soon = email.utils.formatdate(time.time() + 2, usegmt=True)
        with FakeLexq(error(429, "C-007", headers={"Retry-After": soon}), decision()) as fake:
            result, waits = calling(fake)
        self.assertEqual(result.source, "lexq")
        (waited,) = waits.seconds
        self.assertTrue(0 < waited <= 2, waited)

    def test_a_429_without_a_retry_after_it_can_read_is_retried_after_a_longer_wait_than_a_backoff(self) -> None:
        for headers in ({}, {"Retry-After": "soon"}, {"Retry-After": "-1"}, {"Retry-After": "1.5"}):
            with self.subTest(headers=headers), FakeLexq(error(429, "C-007", headers=headers), decision()) as fake:
                result, waits = calling(fake)
                self.assertEqual(result.source, "lexq")
                self.assertEqual(waits.seconds, [1.0])

    def test_a_429_is_not_retried_when_retry_after_asks_for_more_time_than_the_deadline_has_left(self) -> None:
        with FakeLexq(error(429, "C-007", headers={"Retry-After": "30"}), decision()) as fake:
            result, waits = calling(fake, deadline=2)
        self.assertEqual((result.error.reason, result.error.status), ("response", 429))
        self.assertEqual((len(fake.received), waits.seconds), (1, []))

    def test_the_codes_that_the_retry_table_never_retries_are_never_retried(self) -> None:
        for code in ("I-001", "B-008", "P-003"):
            for status in (409, 403, 429, 500, 502, 503, 504):
                with self.subTest(code=code, status=status), FakeLexq(error(status, code)) as fake:
                    result, waits = calling(fake)
                    self.assertEqual((len(fake.received), waits.seconds), (1, []))
                    self.assertEqual((result.error.status, result.error.error_code), (status, code))

    def test_a_503_with_a_code_the_retry_table_does_not_name_is_retried_by_its_status(self) -> None:
        with FakeLexq(error(503, "P-001"), decision()) as fake:
            result, _ = calling(fake)
        self.assertEqual((result.source, len(fake.received)), ("lexq", 2))

    def test_a_code_that_is_retried_is_retried_whatever_the_status(self) -> None:
        for status in (400, 500, 502, 504, 302, 200):
            with self.subTest(status=status), FakeLexq(json_answer(status, {"result": "ERROR", "errorCode": "I-002"}), decision()) as fake:
                result, waits = calling(fake)
                self.assertEqual((result.source, waits.seconds), ("lexq", [1.0]))

    def test_any_other_answer_is_not_retried(self) -> None:
        cases = [
            error(400, "P-015"), error(401, "A-003"), error(404, "P-001"), error(500, "C-004"), error(501, "C-004"),
            raw(302, b"", {"Location": "/x"}), json_answer(200, {"result": "ERROR", "errorCode": "X-1"}),
        ]
        for responder in cases:
            with FakeLexq(responder) as fake:
                result, waits = calling(fake)
                self.assertEqual((result.source, len(fake.received), waits.seconds), ("fallback", 1, []))

    def test_retries_stop_after_the_attempt_limit_even_when_the_deadline_has_time_left(self) -> None:
        with FakeLexq(error(503, "C-004")) as fake:
            result, _ = calling(fake, deadline=60)
        self.assertEqual(len(fake.received), _contract.MAX_ATTEMPTS)
        self.assertEqual(_contract.MAX_ATTEMPTS, 4)
        self.assertEqual([(a.outcome, a.status, a.error_code) for a in result.error.attempts],
                         [("response", 503, "C-004")] * 4)

    def test_the_client_or_a_call_can_turn_retries_off_and_a_call_can_turn_them_on(self) -> None:
        with FakeLexq(error(503, "C-004")) as fake:
            client_for(fake, retries=False).execute("g", {}, fallback=lambda e: e)
            self.assertEqual(len(fake.received), 1)
            client = client_for(fake, retries=False)
            client._sleep = Waits()  # type: ignore[attr-defined]
            client.execute("g", {}, fallback=lambda e: e, retries=True)
            self.assertEqual(len(fake.received), 5)
            client_for(fake).execute("g", {}, fallback=lambda e: e, retries=False)
            self.assertEqual(len(fake.received), 6)

    def test_every_code_the_client_branches_on_is_an_error_code_of_values_json(self) -> None:
        values = json.loads((Path(__file__).parent.parent / "spec" / "values.json").read_text(encoding="utf-8"))
        codes = {entry["code"] for entry in values["errorCodes"]}
        for code in (_retry.KEY_IN_USE, _retry.KEY_SPENT, _retry.QUOTA_EXCEEDED, _retry.ACTION_FAILED):
            self.assertIn(code, codes)


if __name__ == "__main__":
    unittest.main()
