"""How the client reads an answer that may not be a decision."""

import http.client
import json
import socket
import time
import unittest
import uuid
from typing import Any
from unittest import mock

from fake_lexq import FakeLexq, client_for, json_answer, raw, raw_server

import lexq
from lexq import _contract, _http


def failure(fake: "FakeLexq | str", **options: Any) -> lexq.LexqError:
    result = client_for(fake, **options).execute("g", {}, fallback=lambda e: e)
    assert isinstance(result, lexq.FallbackResult), result
    return result.error


def padded(size: int) -> bytes:
    """A decision body of exactly size bytes."""
    head = b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"now","totalProcessingTimeMs":1,"pad":"'
    tail = b'"}}'
    return head + b"x" * (size - len(head) - len(tail)) + tail


def in_chunks(body: bytes, size: int) -> bytes:
    """The body framed as chunks of size bytes, with the last chunk and no trailer."""
    framed = [b"%x\r\n%s\r\n" % (len(body[start : start + size]), body[start : start + size]) for start in range(0, len(body), size)]
    return b"".join(framed) + b"0\r\n\r\n"


def failure_and_bytes_read(base_url: str) -> tuple[lexq.LexqError, int]:
    """The error of a call without retries, and how many bytes the client read from its socket."""
    read = [0]

    class Counting(socket.socket):
        def recv_into(self, buffer: Any, *args: Any) -> int:
            count = super().recv_into(buffer, *args)
            read[0] += count
            return count

    with mock.patch("socket.socket", Counting):
        caught = failure(base_url, retries=False)
    return caught, read[0]


class ReadingTest(unittest.TestCase):
    def test_the_body_is_read_for_every_status_and_the_code_and_message_arrive_with_the_status(self) -> None:
        for status in (400, 401, 403, 404, 409, 413, 415, 422, 429, 500, 502, 503, 504):
            with self.subTest(status=status), FakeLexq(
                json_answer(status, {"result": "ERROR", "errorCode": "X-1", "message": "Told."})
            ) as fake:
                caught = failure(fake, retries=False)
                self.assertEqual((caught.reason, caught.status, caught.error_code), ("response", status, "X-1"))
                self.assertEqual(str(caught), f"LexQ answered {status} X-1: Told.")

    def test_a_redirect_is_never_followed_and_keeps_its_status_and_code(self) -> None:
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status), FakeLexq(
                json_answer(status, {"result": "ERROR", "errorCode": "R-1"}, {"Location": "https://elsewhere.example"})
            ) as fake:
                caught = failure(fake)
                self.assertEqual(len(fake.received), 1)
                self.assertEqual((caught.status, caught.error_code), (status, "R-1"))
                self.assertEqual(str(caught), f"LexQ answered {status} R-1, a redirect, which the client does not follow")
        with FakeLexq(raw(302, b"", {"Location": "/other"})) as fake:
            self.assertEqual(str(failure(fake)), "LexQ answered 302, a redirect, which the client does not follow")

    def test_a_body_that_is_not_json_is_a_failure_that_keeps_its_status(self) -> None:
        cases = [
            (raw(404, b"<html>Not Found</html>"), "LexQ answered 404 with a body that is not JSON"),
            (raw(200, b"\xff\xfe"), "LexQ answered 200 with a body that is not JSON"),
            (raw(200, b'{"result":"SUCCESS","data":{"n":NaN}}'), "LexQ answered 200 with a body that is not JSON"),
            (json_answer(400, [{"errorCode": "X-1"}]), "LexQ answered 400 with JSON that is not an object"),
            (json_answer(500, "text"), "LexQ answered 500 with JSON that is not an object"),
        ]
        for responder, message in cases:
            with self.subTest(message=message), FakeLexq(responder) as fake:
                caught = failure(fake, retries=False)
                self.assertEqual(str(caught), message)
                self.assertIsNone(caught.error_code)

    def test_a_decision_at_each_shape_limit_is_read_and_one_past_it_is_a_failure_that_keeps_its_status(self) -> None:
        deepest, longest = _contract.MAX_RESPONSE_NESTING_DEPTH, _contract.MAX_RESPONSE_NUMBER_LENGTH

        def answer(levels: int, number: str) -> Any:
            # The body's outermost braces, data, and inputFacts are the first three levels. The
            # list in "wide" makes the body hold more opening brackets than the limit, so the
            # client follows every bracket to count the depth.
            facts = '{"deep":' + "[" * (levels - 3) + "]" * (levels - 3) + ',"wide":[],"amount":' + number + "}"
            data = '{"traceId":"t","executedAt":"now","totalProcessingTimeMs":1,"inputFacts":' + facts + "}"
            return raw(200, ('{"result":"SUCCESS","data":' + data + "}").encode())

        amount = "1." + "5" * (longest - 2)
        with FakeLexq(answer(deepest, amount)) as fake:
            result = client_for(fake).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(result.source, "lexq")
        self.assertEqual(str(result.input_facts["amount"]), amount)
        cases = [
            (answer(deepest + 1, "1"), f"LexQ answered 200 with a body nested deeper than {deepest} levels"),
            (answer(deepest, amount + "5"), f"LexQ answered 200 with a number longer than {longest} characters"),
        ]
        for responder, message in cases:
            with self.subTest(message=message), FakeLexq(responder) as fake:
                caught = failure(fake, retries=False)
                self.assertEqual((caught.reason, caught.status, str(caught)), ("response", 200, message))

    def test_lexqs_message_stays_on_one_line_and_within_the_limit(self) -> None:
        def said(message: str) -> str:
            with FakeLexq(json_answer(400, {"result": "ERROR", "errorCode": "X-1", "message": message})) as fake:
                return str(failure(fake))

        self.assertEqual(said("a\r\nINFO forged"), "LexQ answered 400 X-1: a INFO forged")
        self.assertEqual(said("a\N{LINE SEPARATOR}b\N{PARAGRAPH SEPARATOR}c\N{RIGHT-TO-LEFT OVERRIDE}d\x00e\x7ff"), "LexQ answered 400 X-1: a b c d e f")
        self.assertEqual(said("\N{NO-BREAK SPACE} lead and trail \N{IDEOGRAPHIC SPACE}"), "LexQ answered 400 X-1: lead and trail")
        self.assertEqual(said("\r\n\N{LINE SEPARATOR}"), "LexQ answered 400 X-1")
        prefix = "LexQ answered 400 X-1: "
        self.assertEqual(said("x" * _contract.MAX_MESSAGE_LENGTH), prefix + "x" * _contract.MAX_MESSAGE_LENGTH)
        self.assertEqual(said("x" * (_contract.MAX_MESSAGE_LENGTH + 1)), prefix + "x" * _contract.MAX_MESSAGE_LENGTH + "...")
        # A character outside the Basic Multilingual Plane takes two code units, and a cut never
        # splits it.
        emoji = "x" * (_contract.MAX_MESSAGE_LENGTH - 1) + "\N{GRINNING FACE}"
        self.assertEqual(said(emoji), prefix + "x" * (_contract.MAX_MESSAGE_LENGTH - 1) + "...")

    def test_an_error_code_of_the_wrong_form_is_not_kept(self) -> None:
        kept = "A" * _contract.MAX_ERROR_CODE_LENGTH
        for code, expected in [(kept, kept), ("ACT_033-x", "ACT_033-x"), (kept + "A", None), ("", None),
                               ("P-0\n15", None), ("P 015", None), ("P-0\N{ARABIC-INDIC DIGIT THREE}5", None),
                               (15, None), (None, None)]:
            with self.subTest(code=code), FakeLexq(json_answer(400, {"result": "ERROR", "errorCode": code})) as fake:
                self.assertEqual(failure(fake).error_code, expected)

    def test_the_error_keeps_the_trace_id_of_a_recorded_failure_when_it_has_the_form(self) -> None:
        kept = "t" * _contract.MAX_TRACE_ID_LENGTH
        # LexQ's trace IDs are UUIDs.
        like_lexqs = str(uuid.UUID(int=1))
        # Letters and digits outside ASCII, such as an accented letter or an Arabic-Indic digit, are
        # not of the form.
        for trace, expected in [(like_lexqs, like_lexqs), (kept, kept), ("A_b-9", "A_b-9"), (kept + "t", None), ("", None),
                                ("a\nb", None), ("a b", None), ("t\N{LATIN SMALL LETTER E WITH ACUTE}", None),
                                ("t\N{ARABIC-INDIC DIGIT THREE}", None), (15, None), (None, None)]:
            body = {"result": "ERROR", "errorCode": "P-015", "data": {"traceId": trace}}
            with self.subTest(trace=trace), FakeLexq(json_answer(400, body)) as fake:
                self.assertEqual(failure(fake).trace_id, expected)
        traced = {"traceId": like_lexqs}
        # Only an answer whose result is ERROR reports a failed execution.
        untraced = [
            json_answer(404, {"result": "ERROR", "errorCode": "P-001"}),
            json_answer(404, {"result": "ERROR", "data": [traced]}),
            json_answer(404, {"result": "ERROR", "traceId": like_lexqs}),
            json_answer(500, {"result": "SUCCESS", "data": traced}),
            json_answer(200, {"result": "SUCCESS", "data": traced}),
            json_answer(404, {"data": traced}),
        ]
        for responder in untraced:
            with FakeLexq(responder) as fake:
                self.assertIsNone(failure(fake, retries=False).trace_id)
        redirect = json_answer(302, {"result": "ERROR", "data": traced}, {"Location": "https://elsewhere.example"})
        with FakeLexq(redirect) as fake:
            self.assertEqual(failure(fake).trace_id, like_lexqs)

    def test_the_error_keeps_only_the_trace_id_of_the_answer_the_call_ended_on(self) -> None:
        traced = json_answer(503, {"result": "ERROR", "errorCode": "C-004", "data": {"traceId": "t-1"}})
        with FakeLexq(traced, json_answer(400, {"result": "ERROR", "errorCode": "P-015"})) as fake:
            caught = failure(fake)
        self.assertEqual([a.status for a in caught.attempts], [503, 400])
        self.assertIsNone(caught.trace_id)
        with FakeLexq(traced) as fake:
            self.assertEqual(failure(fake, retries=False).trace_id, "t-1")

    def test_the_code_is_read_from_error_code_not_code(self) -> None:
        with FakeLexq(json_answer(409, {"result": "ERROR", "code": "I-002"})) as fake:
            caught = failure(fake)
        self.assertIsNone(caught.error_code)
        self.assertEqual(len(fake.received), 1)

    def test_only_a_2xx_with_result_success_carries_a_decision(self) -> None:
        good = {"traceId": "t", "executedAt": "now", "totalProcessingTimeMs": 1}
        cases = [
            (json_answer(200, {"result": "ERROR", "errorCode": "X-1", "data": good}), "LexQ answered 200 X-1 without result SUCCESS"),
            (json_answer(200, {"data": good}), "LexQ answered 200 without result SUCCESS"),
            (json_answer(400, {"result": "SUCCESS", "data": good}), "LexQ answered 400 with result SUCCESS, which only a 2xx status can carry"),
            (json_answer(200, {"result": "SUCCESS"}), "LexQ answered 200 with result SUCCESS but no data"),
            (json_answer(200, {"result": "SUCCESS", "data": [good]}), "LexQ answered 200 with result SUCCESS but no data"),
        ]
        for responder, message in cases:
            with self.subTest(message=message), FakeLexq(responder) as fake:
                self.assertEqual(str(failure(fake, retries=False)), message)
        with FakeLexq(json_answer(201, {"result": "SUCCESS", "data": good})) as fake:
            result = client_for(fake).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(result.source, "lexq")

    def test_a_body_as_large_as_the_limit_is_read_and_a_larger_one_is_a_failure_that_keeps_its_status(self) -> None:
        largest = padded(_contract.MAX_RESPONSE_BYTES)
        with FakeLexq(raw(200, largest)) as fake:
            result = client_for(fake).execute("g", {}, fallback=lambda e: e)
        self.assertEqual(result.source, "lexq")

        def chunked(conn: Any) -> None:
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
            body = padded(_contract.MAX_RESPONSE_BYTES + 1)
            for start in range(0, len(body), 1 << 20):
                part = body[start : start + (1 << 20)]
                conn.sendall(b"%x\r\n" % len(part) + part + b"\r\n")
            conn.sendall(b"0\r\n\r\n")

        caught = failure(raw_server(chunked), retries=False)
        self.assertEqual((caught.reason, caught.status), ("response", 200))
        self.assertEqual(str(caught), "LexQ answered 200 with a body larger than 16777216 bytes")

    def test_a_body_as_large_as_the_limit_is_read_however_it_is_framed(self) -> None:
        # In 64-byte chunks, the framing adds about 1.5 MiB to the body. Only the body counts.
        def chunked(conn: Any) -> None:
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + in_chunks(padded(_contract.MAX_RESPONSE_BYTES), 64))

        result = client_for(raw_server(chunked), retries=False).execute("g", {}, fallback=lambda e: e)
        self.assertEqual((result.source, result.trace_id), ("lexq", "t"))

    def test_a_chunk_size_that_is_not_only_hexadecimal_digits_is_a_broken_connection(self) -> None:
        # http.client reads -1 as a size, and Python 3.11.18 and 3.13.12 then read the chunk until
        # the connection closes. The client stops at the size line instead.
        sizes = [b"-1", b"-2", b"-" + b"f" * 40, b"+1", b"1_0", b"0x10", b" 1", b"", b"g", b"1" * 17]
        for size in sizes:

            def endless(conn: Any, size: bytes = size) -> None:
                conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + size + b"\r\n")
                block = b"x" * (1 << 20)
                for _ in range(32):
                    conn.sendall(block)

            with self.subTest(size=size):
                caught, read = failure_and_bytes_read(raw_server(endless))
                self.assertEqual((caught.reason, caught.status), ("connection", None))
                self.assertEqual(str(caught), "Could not reach LexQ: http.client.IncompleteRead")
                self.assertLess(read, 1 << 20)

    def test_chunk_sizes_in_either_case_and_with_extensions_are_read(self) -> None:
        body = padded(300)

        def chunked(conn: Any) -> None:
            framed = b"a\r\n%s\r\nA;name=value\r\n%s\r\n00000000000000000100 \t;x\r\n%s\r\n" % (body[:10], body[10:20], body[20:276])
            rest = body[276:]
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + framed + b"%x\r\n%s\r\n0\r\n\r\n" % (len(rest), rest))

        result = client_for(raw_server(chunked), retries=False).execute("g", {}, fallback=lambda e: e)
        self.assertEqual((result.source, result.trace_id), ("lexq", "t"))

    def test_interim_answers_are_skipped_however_much_they_carry(self) -> None:
        # Four answers of about 6 MB of headers each, more than 23 MB together.
        pad = b"".join(b"X-Pad-%d: %s\r\n" % (i, b"x" * 60_000) for i in range(99))
        self.assertGreater(4 * len(pad), _contract.MAX_RESPONSE_BYTES + 2**20)
        body = b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"now","totalProcessingTimeMs":1}}'
        final = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        for status_line in (b"100 Continue", b"103 Early Hints"):

            def answers(conn: Any, status_line: bytes = status_line) -> None:
                for _ in range(4):
                    conn.sendall(b"HTTP/1.1 " + status_line + b"\r\n" + pad + b"\r\n")
                conn.sendall(final)

            with self.subTest(status_line=status_line):
                result = client_for(raw_server(answers), retries=False).execute("g", {}, fallback=lambda e: e)
                self.assertEqual((result.source, result.trace_id), ("lexq", "t"))

    def test_interim_answers_before_the_final_one_are_skipped(self) -> None:
        body = b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"now","totalProcessingTimeMs":1}}'
        final = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        hints = b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n"
        several = b"".join(b"HTTP/1.1 %s\r\n\r\n" % line for line in (b"100 Continue", b"102 Processing", b"103 Early Hints", b"199 Other"))
        cases = {
            # In one write, the final answer reaches the buffer that read the interim one.
            "103 in the same write": (hints + final,),
            "103 written apart": (hints, final),
            "100, 102, 103, and 199": (several, final),
        }
        for name, writes in cases.items():

            def answer(conn: Any, writes: tuple[bytes, ...] = writes) -> None:
                for data in writes:
                    conn.sendall(data)
                    time.sleep(0.05)

            with self.subTest(name):
                result = client_for(raw_server(answer)).execute("g", {}, fallback=lambda e: e)
                self.assertEqual((result.source, result.trace_id), ("lexq", "t"))

    def test_reading_past_interim_answers_passes_on_what_http_client_gives_begin(self) -> None:
        # Later versions of http.client call begin() with keyword arguments, such as
        # support_continue. Every begin() the client calls must get them too.
        given: list[dict[str, Any]] = []
        statuses = iter([103, 103, 200])

        def begin(response: Any, **kwargs: Any) -> None:
            given.append(kwargs)
            response.headers = {}
            response.status = next(statuses)

        with mock.patch.object(http.client.HTTPResponse, "begin", begin):
            response = _http._Response.__new__(_http._Response)
            # What close() reads when the response goes away, which __init__ would have set.
            response.fp = None  # type: ignore[assignment]
            response.begin(support_continue=False)
        self.assertEqual(response.status, 200)
        self.assertEqual(given, [{"support_continue": False}] * 3)

    def test_an_answer_that_switches_protocols_is_a_failed_connection(self) -> None:
        switch = b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n"
        for name, sent in (("101", switch), ("103, then 101", b"HTTP/1.1 103 Early Hints\r\n\r\n" + switch)):

            def answer(conn: Any, sent: bytes = sent) -> None:
                conn.sendall(sent)

            with self.subTest(name):
                caught = failure(raw_server(answer), retries=False)
                self.assertEqual((caught.reason, caught.status, caught.error_code), ("connection", None, None))
                self.assertEqual(str(caught), "Could not reach LexQ: 101 Switching Protocols")
                self.assertEqual([a.outcome for a in caught.attempts], ["connection"])

    def test_an_answer_sent_before_the_whole_body_went_out_is_read(self) -> None:
        def early(conn: Any) -> None:
            body = b'{"result":"ERROR","errorCode":"C-011","message":"Request body too large."}'
            conn.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
            time.sleep(0.2)

        result = client_for(raw_server(early, read_body=False), retries=False).execute(
            "g", {"pad": "x" * (8 * 1024 * 1024)}, fallback=lambda e: e
        )
        caught = result.error
        self.assertEqual((caught.reason, caught.status, caught.error_code), ("response", 413, "C-011"))

    def test_a_body_declared_larger_than_the_limit_is_not_read(self) -> None:
        def declared(conn: Any) -> None:
            conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: %d\r\n\r\n" % (_contract.MAX_RESPONSE_BYTES + 1))
            time.sleep(5)

        started = time.monotonic()
        caught = failure(raw_server(declared), retries=False)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((caught.reason, caught.status), ("response", 503))
        self.assertEqual(str(caught), "LexQ answered 503 with a body larger than 16777216 bytes")

    def test_a_body_cut_short_of_its_declared_length_is_a_broken_connection(self) -> None:
        def cut(conn: Any) -> None:
            conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{"result":"SUCCESS"')

        caught = failure(raw_server(cut), retries=False)
        self.assertEqual(caught.reason, "connection")
        self.assertEqual(str(caught), "Could not reach LexQ: http.client.IncompleteRead")

    def test_a_body_is_read_whatever_its_content_type(self) -> None:
        body = json.dumps({"result": "SUCCESS", "data": {"traceId": "t", "executedAt": "now", "totalProcessingTimeMs": 1}})
        with FakeLexq(raw(200, body.encode(), {"Content-Type": "text/plain"})) as fake:
            self.assertEqual(client_for(fake).execute("g", {}, fallback=lambda e: e).source, "lexq")


if __name__ == "__main__":
    unittest.main()
