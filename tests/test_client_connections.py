"""How the client keeps connections open between calls."""

import os
import threading
import time
import unittest
import warnings
from collections.abc import Callable
from typing import Any
from unittest import mock

from fake_lexq import FakeLexq, Responder, client_for, decision, drop, echo, error, hang, raw, raw_server

import lexq
from lexq import _http

BODY = b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"now","totalProcessingTimeMs":1}}'


def call(client: lexq.LexqClient, **options: Any) -> Any:
    return client.execute("g", {}, fallback=lambda e: e, **options)


def kept(client: lexq.LexqClient) -> list[Any]:
    """The connections the client keeps unused in this process."""
    return client._pool._mine()[1]


def then(responder: Responder, after: Any) -> Responder:
    """Answers as the responder does, then runs after with the handler."""

    def respond(handler: Any) -> None:
        responder(handler)
        after(handler)

    return respond


def at_once(client: lexq.LexqClient, count: int) -> list[Any]:
    """The results of so many calls made at the same time."""
    results: list[Any] = []
    calls = [threading.Thread(target=lambda: results.append(call(client))) for _ in range(count)]
    for thread in calls:
        thread.start()
    for thread in calls:
        thread.join()
    return results


def loses(count: int, answered: int, lose: Callable[[], Responder] = hang) -> Responder:
    """Takes the first count requests together, each on its own connection, answers as many as
    answered says, and handles the rest with lose. A later request on any of those connections
    gets no answer, as after a network device drops a connection without closing it."""
    together = threading.Barrier(count)

    def respond(handler: Any) -> None:
        # One handler serves one connection, so a mark on it marks the connection.
        if getattr(handler, "lost", False):
            hang()(handler)
            return
        if len(handler.fake.received) <= count:
            handler.lost = True
            if together.wait(timeout=5) >= answered:
                lose()(handler)
                return
        decision()(handler)

    return respond


class ConnectionsTest(unittest.TestCase):
    def test_calls_one_after_another_share_one_connection(self) -> None:
        with FakeLexq(decision(), keep_alive=True) as fake:
            client = client_for(fake)
            for _ in range(3):
                self.assertEqual(call(client).source, "lexq")
            self.assertEqual((fake.connections, len(fake.received)), (1, 3))

    def test_a_connection_stays_open_after_an_answer_that_is_not_a_decision(self) -> None:
        with FakeLexq(error(400, "P-015"), decision(), keep_alive=True) as fake:
            client = client_for(fake)
            self.assertEqual(call(client).error.status, 400)
            self.assertEqual(call(client).source, "lexq")
            self.assertEqual(fake.connections, 1)

    def test_an_answer_that_closes_its_connection_leaves_nothing_to_reuse(self) -> None:
        with FakeLexq(raw(200, BODY, {"Connection": "close"}), keep_alive=True) as fake:
            client = client_for(fake)
            for _ in range(2):
                self.assertEqual(call(client, retries=False).source, "lexq")
                # Kept, the connection would be passed over only once the server's close arrived.
                self.assertEqual(kept(client), [])
            self.assertEqual(fake.connections, 2)

    def test_a_connection_that_lexq_closed_while_unused_is_passed_over(self) -> None:
        # LexQ closes an unused connection without saying so in the answer before. Without
        # retries, a call on that connection would fail.
        def close(handler: Any) -> None:
            handler.close_connection = True

        with FakeLexq(then(decision(), close), keep_alive=True) as fake:
            client = client_for(fake)
            self.assertEqual(call(client, retries=False).source, "lexq")
            # The end of the connection reaches the client.
            time.sleep(0.2)
            self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual((fake.connections, len(fake.received)), (2, 2))

    def test_a_connection_that_carried_bytes_no_request_asked_for_is_passed_over(self) -> None:
        def junk(handler: Any) -> None:
            # After the client has read the answer.
            time.sleep(0.1)
            handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
            handler.wfile.flush()

        with FakeLexq(then(decision(), junk), keep_alive=True) as fake:
            client = client_for(fake)
            self.assertEqual(call(client, retries=False).source, "lexq")
            time.sleep(0.3)
            self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual(fake.connections, 2)

    def test_a_connection_that_carried_the_start_of_another_answer_with_its_own_is_not_kept(self) -> None:
        def both(handler: Any) -> None:
            start = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(BODY)
            handler.wfile.write(start + BODY + start[:17])

        with FakeLexq(both, decision(), keep_alive=True) as fake:
            client = client_for(fake)
            self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual(kept(client), [])
            self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual(fake.connections, 2)

    def test_a_connection_unused_for_the_idle_limit_is_closed(self) -> None:
        self.assertEqual(_http._IDLE_LIMIT, 30)
        with mock.patch.object(_http, "_IDLE_LIMIT", 0.2), FakeLexq(decision(), keep_alive=True) as fake:
            client = client_for(fake)
            call(client)
            time.sleep(0.1)
            call(client)
            self.assertEqual(fake.connections, 1)
            time.sleep(0.3)
            call(client)
            self.assertEqual(fake.connections, 2)

    def test_a_keep_alive_header_with_a_shorter_timeout_shortens_the_idle_limit(self) -> None:
        # Half the shortest time the headers give.
        def two_lines(handler: Any) -> None:
            handler.send_response(200)
            handler.send_header("Keep-Alive", "max=100, timeout=60")
            handler.send_header("keep-alive", "timeout=40, Timeout=0000000001")
            handler.send_header("Content-Length", str(len(BODY)))
            handler.end_headers()
            handler.wfile.write(BODY)

        with FakeLexq(two_lines, keep_alive=True) as fake:
            client = client_for(fake)
            call(client)
            time.sleep(0.2)
            call(client)
            self.assertEqual(fake.connections, 1)
            time.sleep(0.7)
            call(client)
            self.assertEqual(fake.connections, 2)
        with FakeLexq(raw(200, BODY, {"Keep-Alive": "timeout=0"}), keep_alive=True) as fake:
            client = client_for(fake)
            call(client)
            self.assertEqual(kept(client), [])

    def test_a_keep_alive_timeout_too_long_for_int_leaves_the_decision_and_the_idle_limit(self) -> None:
        # int() refuses a number of more than 4,300 digits by default.
        with FakeLexq(raw(200, BODY, {"Keep-Alive": "timeout=" + "9" * 5000}), keep_alive=True) as fake:
            client = client_for(fake)
            for _ in range(2):
                self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual(fake.connections, 1)

    def test_a_failed_attempt_leaves_its_connection_closed(self) -> None:
        # A connection whose attempt failed may still carry the answer to it, which a later
        # request on the connection would read as its own.
        with FakeLexq(hang(), decision(), hang(), decision(), keep_alive=True) as fake:
            client = client_for(fake, deadline=1)
            # On a new connection, then on a kept one.
            self.assertEqual(call(client, retries=False, deadline=0.2).error.reason, "deadline")
            self.assertEqual(call(client).source, "lexq")
            self.assertEqual(call(client, retries=False, deadline=0.2).error.reason, "deadline")
            self.assertEqual(call(client).source, "lexq")
            self.assertEqual(fake.connections, 3)

    def test_a_kept_connection_that_lexq_closes_on_the_request_is_retried_on_a_new_one(self) -> None:
        # LexQ can close an unused connection just as the request goes out. Such an attempt is a
        # failed connection, and the call's one retry goes out on a new connection.
        with FakeLexq(decision(), drop(), decision(), keep_alive=True) as fake:
            client = client_for(fake)
            self.assertEqual(call(client).source, "lexq")
            self.assertEqual(call(client).source, "lexq")
            self.assertEqual((fake.connections, len(fake.received)), (2, 3))

    def test_after_a_kept_connection_fails_the_retry_goes_out_on_a_new_connection(self) -> None:
        # Both kept connections are lost, and the retry does not take the other one.
        with FakeLexq(loses(2, answered=2), keep_alive=True) as fake:
            client = client_for(fake, attempt_timeout=0.3)
            at_once(client, 2)
            self.assertEqual(len(kept(client)), 2)
            self.assertEqual(call(client).source, "lexq")
            self.assertEqual(fake.connections, 3)

    def test_after_a_kept_connection_fails_no_other_call_takes_one_unused_since_before(self) -> None:
        with FakeLexq(loses(2, answered=2), keep_alive=True) as fake:
            client = client_for(fake)
            at_once(client, 2)
            self.assertEqual(call(client, retries=False, deadline=0.3).error.reason, "deadline")
            self.assertEqual(call(client, retries=False).source, "lexq")

    def test_after_a_new_connection_fails_the_retry_takes_none_that_answered_before(self) -> None:
        # Four calls open a connection each, and only two get their answers before all four are
        # lost. The retries of the other two do not take the connections that came back.
        for lose in (hang, drop):
            with self.subTest(lose.__name__), FakeLexq(loses(4, answered=2, lose=lose), keep_alive=True) as fake:
                client = client_for(fake, attempt_timeout=0.3)
                self.assertEqual([result.source for result in at_once(client, 4)], ["lexq"] * 4)
                self.assertEqual(len(fake.received), 6)

    def test_after_an_attempt_that_opened_no_connection_the_retry_takes_a_kept_one(self) -> None:
        connect = _http._connect
        for failure in (_http.ConnectionFailed("ConnectionRefusedError"), _http.TimedOut()):

            def fail(*arguments: Any) -> Any:
                opening.side_effect = connect
                # Meanwhile another call opens a connection and gives it back.
                self.assertEqual(call(client).source, "lexq")
                raise failure

            with (
                self.subTest(type(failure).__name__),
                FakeLexq(decision(), keep_alive=True) as fake,
                mock.patch.object(_http, "_connect", side_effect=fail) as opening,
            ):
                client = client_for(fake)
                self.assertEqual(call(client).source, "lexq")
                self.assertEqual((fake.connections, len(fake.received)), (1, 2))

    def test_a_connection_that_came_back_during_a_failed_attempt_stays(self) -> None:
        # It carried an answer after the failed connection was taken, so it was alive then.
        started = threading.Event()

        def respond(handler: Any) -> None:
            if getattr(handler, "dropped", False):
                started.set()
                hang()(handler)
                return
            handler.dropped = len(handler.fake.received) == 1
            decision()(handler)

        with FakeLexq(respond, keep_alive=True) as fake:
            client = client_for(fake, attempt_timeout=0.5)
            call(client)
            failing = threading.Thread(target=call, args=(client,), kwargs={"retries": False, "deadline": 0.5})
            failing.start()
            started.wait(timeout=5)
            # Meanwhile another call opens a connection and gives it back.
            self.assertEqual(call(client).source, "lexq")
            failing.join()
            self.assertEqual(len(kept(client)), 1)
            self.assertEqual(fake.connections, 2)

    def test_a_connection_whose_request_did_not_go_out_whole_is_not_kept(self) -> None:
        # The answer leaves the connection open, but the rest of the body would arrive after it.
        def early(conn: Any) -> None:
            body = b'{"result":"ERROR","errorCode":"C-011","message":"Request body too large."}'
            conn.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body))
            time.sleep(0.2)

        client = client_for(raw_server(early, read_body=False), retries=False)
        caught = client.execute("g", {"pad": "x" * (8 * 1024 * 1024)}, fallback=lambda e: e).error
        self.assertEqual((caught.status, caught.error_code), (413, "C-011"))
        self.assertEqual(kept(client), [])

    def test_the_client_keeps_at_most_so_many_unused_connections(self) -> None:
        self.assertEqual(_http._MAX_IDLE, 64)
        together = threading.Barrier(4)

        def at_once(handler: Any) -> None:
            together.wait(timeout=5)
            decision()(handler)

        with mock.patch.object(_http, "_MAX_IDLE", 2), FakeLexq(at_once, keep_alive=True) as fake:
            client = client_for(fake)
            calls = [threading.Thread(target=call, args=(client,)) for _ in range(4)]
            for thread in calls:
                thread.start()
            for thread in calls:
                thread.join()
            self.assertEqual((fake.connections, len(kept(client))), (4, 2))

    def test_threads_that_call_one_client_at_once_each_read_their_own_answers(self) -> None:
        with FakeLexq(echo(), keep_alive=True) as fake:
            client = client_for(fake)
            mixed: list[str] = []

            def calls(thread: int) -> None:
                for number in range(5):
                    sent = f"{thread}-{number}"
                    result = client.execute("g", {"sent": sent}, fallback=lambda e: e)
                    if result.source != "lexq" or result.input_facts.get("sent") != sent:
                        mixed.append(sent)

            threads = [threading.Thread(target=calls, args=(number,)) for number in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(mixed, [])
            self.assertEqual(len(fake.received), 40)
            self.assertLessEqual(fake.connections, 8)

    @unittest.skipUnless(hasattr(os, "fork"), "needs os.fork")
    def test_a_child_forked_by_os_fork_closes_its_copies_of_its_parents_connections(self) -> None:
        with FakeLexq(decision(), keep_alive=True) as fake:
            client = client_for(fake)
            call(client)
            [inherited] = kept(client)
            # The child gets the parent's process ID here, as it can in a new PID namespace. The
            # at-fork handler closes the child's copies anyway.
            with warnings.catch_warnings(), mock.patch.object(os, "getpid", return_value=os.getpid()):
                # Python 3.12 and later warn that a process with threads, here the fake's, forks.
                warnings.simplefilter("ignore", DeprecationWarning)
                child = os.fork()
            if child == 0:
                os._exit(0 if inherited.sock.fileno() == -1 and not client._pool._kept else 1)
            _, status = os.waitpid(child, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            # The parent's connection still works.
            self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual(fake.connections, 1)

    def test_a_process_with_another_id_does_not_use_the_connections_it_finds(self) -> None:
        # As in a child that C code forked without Python's at-fork handlers.
        with FakeLexq(decision(), keep_alive=True) as fake:
            client = client_for(fake)
            call(client)
            [found] = kept(client)
            with mock.patch.object(os, "getpid", return_value=os.getpid() + 1):
                self.assertEqual(call(client, retries=False).source, "lexq")
            self.assertEqual(found.sock.fileno(), -1)
            self.assertEqual(fake.connections, 2)


if __name__ == "__main__":
    unittest.main()
