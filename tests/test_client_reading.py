"""How the client reads an answer that may not be a decision."""

import json
import socket
import time
import unittest
from typing import Any
from unittest import mock

from fake_lexq import FakeLexq, client_for, json_answer, raw, raw_server

import lexq
from lexq import _contract


def failure(fake: "FakeLexq | str", **options: Any) -> lexq.LexqError:
    result = client_for(fake, **options).execute("g", {}, fallback=lambda e: e)
    assert isinstance(result, lexq.FallbackResult), result
    return result.error


# The most bytes the client reads from one connection: the largest body it reads, 1 MiB more, and
# the one byte that tells it the connection carried more.
MOST_READ = _contract.MAX_RESPONSE_BYTES + 2**20 + 1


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
                               ("P-0\n15", None), ("P 015", None), (15, None), (None, None)]:
            with self.subTest(code=code), FakeLexq(json_answer(400, {"result": "ERROR", "errorCode": code})) as fake:
                self.assertEqual(failure(fake).error_code, expected)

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
        def padded(size: int) -> bytes:
            head = b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"now","totalProcessingTimeMs":1,"pad":"'
            tail = b'"}}'
            return head + b"x" * (size - len(head) - len(tail)) + tail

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

    def test_a_chunk_whose_size_line_says_minus_one_cannot_carry_more_than_the_limit(self) -> None:
        # Some versions of http.client read such a chunk until the connection closes, and the
        # client stops once the connection has carried 1 MiB more than the limit. Later ones
        # refuse the size line.
        def endless(conn: Any) -> None:
            conn.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\n")
            block = b"x" * (1 << 20)
            for _ in range(128):
                conn.sendall(block)

        caught, read = failure_and_bytes_read(raw_server(endless))
        self.assertIn(
            (caught.reason, caught.status, str(caught)),
            [
                ("response", 200, "LexQ answered 200 with a body larger than 16777216 bytes"),
                ("connection", None, "Could not reach LexQ: http.client.IncompleteRead"),
            ],
        )
        self.assertLessEqual(read, MOST_READ)

    def test_a_chunk_whose_size_line_is_below_minus_one_is_a_broken_connection(self) -> None:
        # Some versions of http.client read such a chunk with a read of that size, which raises
        # the error named here. Later ones refuse the size line.
        for size, name in [(b"-2", "ValueError"), (b"-" + b"f" * 40, "OverflowError")]:

            def negative(conn: Any, size: bytes = size) -> None:
                conn.sendall(b"HTTP/1.1 503 Service Unavailable\r\nTransfer-Encoding: chunked\r\n\r\n" + size + b"\r\n")

            with self.subTest(size=size):
                caught = failure(raw_server(negative), retries=False)
                self.assertEqual(caught.reason, "connection")
                self.assertIn(str(caught), [f"Could not reach LexQ: {name}", "Could not reach LexQ: http.client.IncompleteRead"])

    def test_an_endless_run_of_100_continue_answers_stops_once_the_connection_carried_too_much(self) -> None:
        def endless(conn: Any) -> None:
            answer = b"HTTP/1.1 100 Continue\r\nX-Pad: " + b"x" * 60_000 + b"\r\n\r\n"
            for _ in range(1_000):
                conn.sendall(answer)

        caught, read = failure_and_bytes_read(raw_server(endless))
        self.assertEqual((caught.reason, caught.status), ("connection", None))
        self.assertEqual(str(caught), "Could not reach LexQ: http.client.HTTPException")
        self.assertLessEqual(read, MOST_READ)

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
