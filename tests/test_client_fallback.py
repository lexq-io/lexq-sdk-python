"""The fallback: when it runs, what it receives, and what the call returns."""

import datetime
import pickle
import socket
import sys
import traceback
import unittest
from collections.abc import Iterator, Mapping
from decimal import Decimal
from typing import Any
from unittest import mock

from fake_lexq import API_KEY, FakeLexq, client_for, closed_port, decision, error, raw_server

import lexq


class FallbackTest(unittest.TestCase):
    def test_a_call_without_a_fallback_raises_type_error_before_sending_anything(self) -> None:
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            with self.assertRaises(TypeError):
                client.execute("g", {})  # type: ignore[call-arg]
            with self.assertRaises(TypeError):
                client.execute("g", {}, lambda e: e)  # type: ignore[misc]
            with self.assertRaises(TypeError):
                client.execute("g", {}, fallback=None)  # type: ignore[arg-type]
        self.assertEqual(fake.received, [])

    def test_a_lexq_error_that_is_not_retried_uses_the_fallback_too(self) -> None:
        with FakeLexq(error(400, "P-015", "Required fact is missing: amount.")) as fake:
            result = client_for(fake).execute("g", {}, fallback=lambda e: "own value")
        assert isinstance(result, lexq.FallbackResult)
        self.assertEqual((result.source, result.value), ("fallback", "own value"))
        self.assertEqual(str(result.error), "LexQ answered 400 P-015: Required fact is missing: amount.")

    def test_the_error_names_the_reason_lists_every_attempt_and_carries_the_key_the_call_used(self) -> None:
        with FakeLexq(error(503, "C-004"), error(502, "C-004"), error(404, "P-001")) as fake:
            client = client_for(fake)
            client._sleep = lambda seconds: None  # type: ignore[attr-defined]
            result = client.execute("g", {}, fallback=lambda e: e, idempotency_key="key-1")
        caught = result.error
        self.assertIsInstance(caught, lexq.LexqError)
        self.assertIsInstance(caught, Exception)
        self.assertEqual((caught.reason, caught.status, caught.error_code, caught.idempotency_key), ("response", 404, "P-001", "key-1"))
        self.assertEqual([(a.outcome, a.status, a.error_code) for a in caught.attempts],
                         [("response", 503, "C-004"), ("response", 502, "C-004"), ("response", 404, "P-001")])
        self.assertIsInstance(caught.attempts, tuple)
        for attempt in caught.attempts:
            self.assertGreaterEqual(attempt.duration, 0)
            with self.assertRaises(AttributeError):
                attempt.status = 200  # type: ignore[misc]

    def test_when_the_fallback_raises_the_call_raises_that_exception(self) -> None:
        raised = RuntimeError("from the fallback")

        def fallback(error: lexq.LexqError) -> None:
            raise raised

        with FakeLexq(error(400, "P-015")) as fake:
            with self.assertRaises(RuntimeError) as caught:
                client_for(fake).execute("g", {}, fallback=fallback)
        self.assertIs(caught.exception, raised)

    def test_the_result_says_whether_it_is_lexqs_decision_or_the_fallbacks_value(self) -> None:
        with FakeLexq(decision(), error(400, "P-015")) as fake:
            client = client_for(fake)
            first = client.execute("g", {}, fallback=lambda e: "own value")
            second = client.execute("g", {}, fallback=lambda e: "own value")
        self.assertEqual((first.source, type(first)), ("lexq", lexq.DecisionResult))
        self.assertEqual((second.source, type(second)), ("fallback", lexq.FallbackResult))

    def test_a_fallback_may_return_none(self) -> None:
        with FakeLexq(error(400, "P-015")) as fake:
            result = client_for(fake).execute("g", {}, fallback=lambda e: None)
        assert isinstance(result, lexq.FallbackResult)
        self.assertIsNone(result.value)

    def test_a_value_the_client_does_not_send_goes_to_the_fallback_as_invalid_input_and_nothing_is_sent(self) -> None:
        # The body's braces are the first level and the facts or contexts the second, so 30 lists
        # inside them reach the 32 levels LexQ takes.
        deepest: Any = None
        for _ in range(30):
            deepest = [deepest]
        too_deep = [deepest]
        values: list[Any] = [
            float("nan"), float("inf"), Decimal("NaN"), {1, 2}, frozenset(), b"bytes",
            datetime.date(2026, 12, 1), {1: "key that is not a str"}, too_deep, "a\U0000d83d\U0000de00",
        ]
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            for value in values:
                for where in ("facts", "contexts"):
                    with self.subTest(value=repr(value)[:30], where=where):
                        result = client.execute(
                            "g", {"v": value} if where == "facts" else {},
                            contexts={"v": value} if where == "contexts" else None, fallback=lambda e: e,
                        )
                        self.assertEqual(result.error.reason, "invalid_input")
                        self.assertIsInstance(result.error.__cause__, ValueError)
                        self.assertEqual(result.error.attempts, ())
            self.assertEqual(fake.received, [])
            self.assertEqual(client.execute("g", {"v": deepest}, fallback=lambda e: e).source, "lexq")

    def test_when_the_idempotency_key_is_why_nothing_was_sent_the_error_leaves_the_key_out(self) -> None:
        refused = [
            "", " secret-1", "secret-2 ", "line\nsecret-3", "tab\tsecret-4",
            "caf\N{LATIN SMALL LETTER E WITH ACUTE}-secret-5", "\x7fsecret-6",
        ]
        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            for key in refused:
                with self.subTest(key=key):
                    caught = client.execute("g", {}, fallback=lambda e: e, idempotency_key=key).error
                    self.assertEqual(caught.reason, "invalid_input")
                    self.assertIsNone(caught.idempotency_key)
                    self.assertIsInstance(caught.__cause__, ValueError)
                    self.assertNotIn("secret", str(caught))
            self.assertEqual(fake.received, [])
            self.assertEqual(client.execute("g", {}, fallback=lambda e: e, idempotency_key="inner space ok").source, "lexq")
        self.assertEqual(
            str(client_for(fake).execute("g", {}, fallback=lambda e: e, idempotency_key="").error), "idempotency_key is empty"
        )

    def test_when_a_fact_is_why_nothing_was_sent_the_error_keeps_the_calls_key(self) -> None:
        with FakeLexq(decision()) as fake:
            caught = client_for(fake).execute("g", {"a": float("nan")}, fallback=lambda e: e, idempotency_key="key-1").error
        self.assertEqual(str(caught), "facts.a is NaN, which JSON cannot carry")
        self.assertEqual(caught.idempotency_key, "key-1")
        # An int too long to write is refused while another error is handled, which then
        # becomes the refusal's context. The cause keeps neither that nor a traceback: their
        # frames would hold the facts and the client.
        with FakeLexq(decision()) as fake:
            caught = client_for(fake).execute("g", {"big": 10**5000}, fallback=lambda e: e).error
        self.assertEqual(str(caught), "facts.big is an int with more digits than sys.get_int_max_str_digits() allows")
        cause = caught.__cause__
        assert cause is not None
        self.assertEqual((cause.__traceback__, cause.__context__, cause.__cause__), (None, None, None))
        self.assertEqual(str(cause), str(caught))

    def test_an_argument_of_the_wrong_type_raises_without_calling_the_fallback_or_sending_anything(self) -> None:
        def fallback(error: lexq.LexqError) -> None:
            raise AssertionError("the fallback ran")

        with FakeLexq(decision()) as fake:
            client = client_for(fake)
            cases: list[dict[str, Any]] = [
                {"facts": None}, {"facts": [("a", 1)]}, {"contexts": []}, {"idempotency_key": 1},
                {"retries": 1}, {"deadline": "1"}, {"fallback": "not callable"},
            ]
            for case in cases:
                with self.subTest(case=case), self.assertRaises(TypeError):
                    arguments: dict[str, Any] = {"facts": {}, "fallback": fallback, **case}
                    client.execute("g", **arguments)
        self.assertEqual(fake.received, [])

    def test_an_error_survives_pickling(self) -> None:
        with FakeLexq(error(503, "C-004")) as fake:
            caught = client_for(fake, retries=False).execute("g", {}, fallback=lambda e: e, idempotency_key="k").error
        # Unpickles only the bytes this test just made from its own error.
        copy = pickle.loads(pickle.dumps(caught))
        self.assertEqual((str(copy), copy.reason, copy.status, copy.error_code, copy.attempts, copy.idempotency_key),
                         (str(caught), caught.reason, caught.status, caught.error_code, caught.attempts, caught.idempotency_key))

    def test_a_keyboard_interrupt_passes_through_without_the_fallback(self) -> None:
        def fallback(error: lexq.LexqError) -> None:
            raise AssertionError("the fallback ran")

        def interrupt(seconds: float) -> None:
            raise KeyboardInterrupt

        with FakeLexq(error(503, "C-004")) as fake:
            client = client_for(fake)
            client._sleep = interrupt  # type: ignore[attr-defined]
            with self.assertRaises(KeyboardInterrupt):
                client.execute("g", {}, fallback=fallback)
        self.assertEqual(len(fake.received), 1)

    def test_a_refused_value_leaves_no_exception_in_hand_while_the_fallback_runs(self) -> None:
        # logging.exception() in a fallback, or a bare raise, would reach the refusal's traceback,
        # whose frames hold the facts.
        in_hand: list[Any] = []

        def fail_closed(error: lexq.LexqError) -> None:
            in_hand.append(sys.exc_info()[1])
            raise error

        with self.assertRaises(lexq.LexqError) as caught:
            client_for(closed_port()).execute("g", {"a": float("nan")}, fallback=fail_closed)
        self.assertEqual(caught.exception.reason, "invalid_input")
        self.assertEqual(in_hand, [None])
        self.assertIsNone(caught.exception.__context__)

    def test_an_exception_the_facts_raise_while_the_client_reads_them_reaches_the_fallback(self) -> None:
        class Broken(Mapping[str, Any]):
            def __getitem__(self, key: str) -> Any:
                raise RuntimeError("secret changed during iteration")

            def __len__(self) -> int:
                return 1

            def __iter__(self) -> Iterator[str]:
                return iter(["a"])

        caught = client_for(closed_port()).execute("g", {"nested": Broken()}, fallback=lambda e: e).error
        said = "The facts or contexts raised RuntimeError while the client read them"
        self.assertEqual((caught.reason, str(caught)), ("invalid_input", said))
        cause = caught.__cause__
        assert cause is not None
        self.assertEqual((type(cause).__name__, str(cause), cause.__traceback__, cause.__context__),
                         ("UnsendableValueError", said, None, None))

        # A class name that would break the line, or run long, is left out.
        for name in ("A\nB", "A" * 201):
            odd = type(name, (RuntimeError,), {})

            class Raising(Broken):
                def __getitem__(self, key: str, odd: Any = odd) -> Any:
                    raise odd()

            with self.subTest(name=name[:5]):
                caught = client_for(closed_port()).execute("g", {"nested": Raising()}, fallback=lambda e: e).error
                self.assertEqual(str(caught), "The facts or contexts raised an exception while the client read them")

    def test_a_keyboard_interrupt_while_reading_the_answer_closes_the_socket(self) -> None:
        reading: list[socket.socket] = []

        class Interrupted(socket.socket):
            def recv_into(self, *args: Any) -> int:
                reading.append(self)
                raise KeyboardInterrupt

        base_url = raw_server(lambda conn: conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}"))
        with mock.patch("socket.socket", Interrupted), self.assertRaises(KeyboardInterrupt):
            client_for(base_url).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(len(reading), 1)
        self.assertEqual(reading[0].fileno(), -1)

    def test_a_keyboard_interrupt_while_connecting_closes_the_socket(self) -> None:
        closed: list[bool] = []

        class Interrupted(socket.socket):
            def connect(self, address: Any) -> None:
                raise KeyboardInterrupt

            def close(self) -> None:
                closed.append(True)
                super().close()

        base_url = closed_port()
        with mock.patch("socket.socket", Interrupted), self.assertRaises(KeyboardInterrupt):
            client_for(base_url).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(closed, [True])

    def test_a_traceback_through_a_fallback_that_raises_holds_no_api_key(self) -> None:
        # A fallback that fails closed raises. Tools that report errors can record the local
        # variables of every frame the exception passed through, execute's among them.
        def fail_closed(error: lexq.LexqError) -> None:
            raise error

        # Caught with try, because assertRaises drops the traceback.
        with FakeLexq(error(503, "C-004")) as fake:
            client = client_for(fake, retries=False)
            try:
                client.execute("g", {}, fallback=fail_closed)
            except lexq.LexqError as raised:
                shown = "".join(traceback.TracebackException.from_exception(raised, capture_locals=True).format())
            else:
                self.fail("the fallback's exception did not reach the caller")
        self.assertIn("in execute", shown)
        self.assertIn("body = b'{", shown)
        self.assertNotIn(API_KEY, shown)


if __name__ == "__main__":
    unittest.main()
