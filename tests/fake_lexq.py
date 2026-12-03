"""A local stand-in for LexQ that the client tests call instead of LexQ.

The n-th request gets the n-th responder's answer, and every later request gets the last
responder's. Each request is recorded with its method, path, headers, body, and arrival time.
"""

import json
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, NamedTuple

import lexq

API_KEY = "test-key-1"


def client_for(fake: "FakeLexq | str", **options: Any) -> lexq.LexqClient:
    """A client of the fake that draws the shortest wait each range allows, so tests run fast."""
    base_url = fake if isinstance(fake, str) else fake.base_url
    client = lexq.LexqClient(API_KEY, base_url=base_url, **options)
    client._uniform = lambda low, high: low  # type: ignore[attr-defined]
    return client


def raw_server(script: Callable[[socket.socket], None], read_body: bool = True) -> str:
    """The base URL of a one-connection server that reads a request and then runs script with
    the connection, for answers that an HTTP server cannot give. With read_body False, it reads
    only the request's headers."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def run() -> None:
        conn, _ = server.accept()
        try:
            request = b""
            while b"\r\n\r\n" not in request:
                received = conn.recv(65536)
                if not received:
                    # The client closed the connection before the request ended.
                    return
                request += received
            # The whole body too: closing with unread bytes sends a reset instead of an end of file.
            head, _, body = request.partition(b"\r\n\r\n")
            length = next(
                (int(line.split(b":", 1)[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")),
                0,
            )
            while read_body and len(body) < length:
                received = conn.recv(65536)
                if not received:
                    return
                body += received
            script(conn)
        except OSError:
            pass
        finally:
            conn.close()
            server.close()

    threading.Thread(target=run, daemon=True).start()
    return f"http://127.0.0.1:{port}"


def closed_port() -> str:
    """The base URL of a port where nothing listens."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


class Received(NamedTuple):
    method: str
    path: str
    headers: Mapping[str, str]
    """Header names in lower case. The first of a repeated header counts."""
    body: bytes
    at: float
    """When the request was whole, by time.monotonic()."""


Responder = Callable[["_Handler"], None]


class FakeLexq:
    """Answers each request with the next responder, on 127.0.0.1 and a free port.

    By default it answers in HTTP/1.0 and closes each connection after its answer, so each
    attempt opens its own connection. With keep_alive, it answers in HTTP/1.1 and keeps a
    connection open after an answer that has a Content-Length, as LexQ does, and responders go
    by the order requests arrive in. With tls, it serves TLS with that context at
    https://localhost, and keeps connections open too.
    """

    def __init__(self, *responders: Responder, keep_alive: bool = False, tls: ssl.SSLContext | None = None) -> None:
        if not responders:
            raise ValueError("give at least one responder")
        self.received: list[Received] = []
        self._responders = responders
        self._lock = threading.Lock()
        self._by_request = keep_alive or tls is not None
        self._tls = tls is not None
        self.closed = threading.Event()
        fake = self

        class Handler(_Handler):
            protocol_version = "HTTP/1.1" if fake._by_request else "HTTP/1.0"

            def do_POST(self) -> None:
                fake._answer(self)

        self._server = _Server(("127.0.0.1", 0), Handler, tls)
        # shutdown() waits for the loop to look again, every half second by default.
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    @property
    def base_url(self) -> str:
        if self._tls:
            return f"https://localhost:{self._server.server_address[1]}"
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def connections(self) -> int:
        """How many connections the server has accepted."""
        return self._server.accepted

    def close(self) -> None:
        self.closed.set()
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "FakeLexq":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _answer(self, handler: "_Handler") -> None:
        length = int(handler.headers.get("Content-Length", "0"))
        body = handler.rfile.read(length)
        headers: dict[str, str] = {}
        for name, value in handler.headers.items():
            headers.setdefault(name.lower(), value)
        with self._lock:
            if self._by_request:
                index = min(len(self.received), len(self._responders) - 1)
            else:
                index = min(self._server.order.pop(id(handler.request)), len(self._responders) - 1)
            self.received.append(Received(handler.command, handler.path, headers, body, time.monotonic()))
        handler.fake = self
        handler.body = body
        self._responders[index](handler)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # The default of 5 makes the system reset connections that many threads open at once.
    request_queue_size = 128

    def __init__(self, address: Any, handler: Any, tls: ssl.SSLContext | None = None) -> None:
        super().__init__(address, handler)
        self.accepted = 0
        self.order: dict[int, int] = {}
        self.tls = tls

    def process_request(self, request: Any, client_address: Any) -> None:
        # Without keep_alive, responders go by the order connections arrive in, which the one
        # thread that accepts them sees, not by the order their handlers happen to run. Each
        # attempt then opens its own connection.
        self.order[id(request)] = self.accepted
        self.accepted += 1
        super().process_request(request, client_address)

    def finish_request(self, request: Any, client_address: Any) -> None:
        if self.tls is None:
            super().finish_request(request, client_address)
            return
        # The handshake runs in the thread that serves the connection, so a client that refuses
        # the certificate holds up no other.
        secured = self.tls.wrap_socket(request, server_side=True)
        try:
            super().finish_request(secured, client_address)
        finally:
            secured.close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A responder that drops the connection, or a client that gives up on a slow answer,
        # leaves the handler writing to a closed socket. That is the point of the test.
        pass


class _Handler(BaseHTTPRequestHandler):
    fake: FakeLexq
    body: bytes

    def log_message(self, format: str, *args: Any) -> None:
        pass


def echo() -> Responder:
    """A decision whose inputFacts and inputContexts are the request's facts and contexts, byte
    for byte, cut out of the body as they were written."""

    def respond(handler: _Handler) -> None:
        text = handler.body.decode("utf-8")
        decoder = json.JSONDecoder()
        start = len('{"facts":')
        _, end = decoder.raw_decode(text, start)
        facts = text[start:end]
        contexts = "{}"
        if text.startswith(',"contexts":', end):
            begin = end + len(',"contexts":')
            _, close = decoder.raw_decode(text, begin)
            contexts = text[begin:close]
        body = (
            '{"result":"SUCCESS","data":{"traceId":"echo","executedAt":"2026-12-01T00:00:00Z",'
            f'"totalProcessingTimeMs":1,"inputFacts":{facts},"inputContexts":{contexts}}}}}'
        )
        raw(200, body.encode("utf-8"), {"Content-Type": "application/json"})(handler)

    return respond


def raw(status: int, body: bytes, headers: Mapping[str, str] | None = None) -> Responder:
    """Answers with the status, the headers, and the body as they are."""

    def respond(handler: _Handler) -> None:
        handler.send_response(status)
        for name, value in (headers or {}).items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    return respond


def json_answer(status: int, value: Any, headers: Mapping[str, str] | None = None) -> Responder:
    return raw(status, json.dumps(value).encode("utf-8"), {"Content-Type": "application/json", **(headers or {})})


def decision(data: Mapping[str, Any] | None = None, status: int = 200) -> Responder:
    """A decision, with LexQ's own fields filled in where data leaves them out."""
    filled = {
        "traceId": "trace-1",
        "executedAt": "2026-12-01T00:00:00Z",
        "totalProcessingTimeMs": 3,
        "inputFacts": {},
        "mutatedFacts": {},
        "generatedVariables": {},
        "inputContexts": {},
        "executionTraces": [],
        "decisionTraces": [],
        **(data or {}),
    }
    return json_answer(status, {"result": "SUCCESS", "data": filled})


def error(status: int, code: str, message: str = "Something went wrong.", headers: Mapping[str, str] | None = None) -> Responder:
    return json_answer(status, {"result": "ERROR", "errorCode": code, "message": message}, headers)


def hang() -> Responder:
    """Never answers, until the server closes."""

    def respond(handler: _Handler) -> None:
        handler.fake.closed.wait()
        handler.close_connection = True

    return respond


def drop() -> Responder:
    """Closes the connection without an answer."""

    def respond(handler: _Handler) -> None:
        handler.close_connection = True
        handler.connection.shutdown(socket.SHUT_RDWR)

    return respond


def after(seconds: float, responder: Responder) -> Responder:
    """Waits, then answers as the responder does."""

    def respond(handler: _Handler) -> None:
        time.sleep(seconds)
        responder(handler)

    return respond


def trickle(every: float, total: int = 200) -> Responder:
    """Sends the headers, then one byte of the body at a time, one every so many seconds."""

    def respond(handler: _Handler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", str(total))
        handler.end_headers()
        try:
            for _ in range(total):
                handler.wfile.write(b" ")
                handler.wfile.flush()
                time.sleep(every)
        except OSError:
            pass

    return respond
