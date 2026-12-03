"""One HTTP attempt within a deadline: resolve the host, connect, send the request, and read the
answer, with every step cut to the time the attempt has left.

http.client applies a socket's timeout to one read at a time, so a server that sends one byte
just inside the timeout can hold an attempt open for far longer. Here every read and every send
gets the time left before the deadline, and none starts once that time is gone. The host name
is resolved in a worker thread, because socket.getaddrinfo takes no timeout.
"""

import http.client
import io
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple


class TimedOut(Exception):
    """The attempt's deadline passed before the answer was whole."""


class ConnectionFailed(Exception):
    """The attempt could not connect, the connection broke before the answer was whole, or what
    came back was not an answer the client can read. name says what kind of failure it was and
    quotes nothing that came over the network: the class of the error behind it, such as
    ConnectionRefusedError, or 101 Switching Protocols for an answer that switches protocols."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class _TooMuch(Exception):
    """The connection carried more bytes than an answer within the limit can."""


class _Response(http.client.HTTPResponse):
    """An answer read past every 1xx answer before it except a 101. http.client skips a 100
    itself, and returns any other 1xx as if it were the final answer."""

    def begin(self, *args: Any, **kwargs: Any) -> None:
        # Later versions of http.client pass begin() keyword arguments, such as support_continue,
        # so every call passes on what it was given.
        super().begin(*args, **kwargs)
        # A 101 is left for send(): it switches protocols, which only a client that asked for the
        # switch can handle.
        while 102 <= self.status < 200:
            # begin() reads nothing while headers is set. The next answer is read through the same
            # buffered file, which may already hold its first bytes.
            self.headers = None  # type: ignore[assignment]
            super().begin(*args, **kwargs)


class Answer(NamedTuple):
    """What came back: the status, the headers, and the body, which is None when it is larger
    than the limit and was not read in full."""

    status: int
    headers: Mapping[str, str]
    body: bytes | None


class Target(NamedTuple):
    """Where requests go: the host, the port, whether to use TLS, and the path in front of the
    API path."""

    host: str
    port: int
    tls: bool
    prefix: str


_CHUNK = 64 * 1024
# What an answer can carry on top of its body: the status line, the headers, and the framing of
# a chunked body. The bytes read from the connection are counted against the limit plus this,
# because some versions of http.client read a chunk whose size line says -1 until the connection
# closes.
_HEADROOM = 1024 * 1024
# How many lookups may run at once. A lookup that hangs holds its thread until the system gives
# up on it, so without a cap, calls during a DNS outage would pile up threads.
_MAX_RESOLVING = 16
_RESOLVING = threading.BoundedSemaphore(_MAX_RESOLVING)


def _forget_resolutions() -> None:
    # In a forked child, the slots that the parent's running lookups hold stay taken, because the
    # threads that would give them back do not exist there.
    global _RESOLVING
    _RESOLVING = threading.BoundedSemaphore(_MAX_RESOLVING)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_resolutions)


def _name(error: BaseException) -> str:
    cls = type(error)
    return cls.__qualname__ if cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}"


def _ran_out(error: OSError) -> bool:
    """Whether the error is the timeout the client set on the socket, which Python raises as a
    TimeoutError without an errno. A TimeoutError with ETIMEDOUT is the system giving up on the
    connection, which can come before the deadline."""
    return isinstance(error, TimeoutError) and error.errno is None


def send(
    target: Target,
    context: ssl.SSLContext | None,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    deadline: float,
    limit: int,
) -> Answer:
    """POSTs the body and returns the answer, reading at most limit bytes of its body.

    The deadline is a time.monotonic() value. Interim answers before the final one, 100 and 102
    to 199, are skipped. Raises TimedOut when the deadline passes first, and ConnectionFailed
    when the host cannot be resolved or reached, TLS fails, the connection breaks, it carries
    something that is not HTTP or more bytes before the headers end than an answer within the
    limit can, or the answer is a 101, which switches protocols.
    """
    sock = _connect(target, context, deadline)
    try:
        connection: http.client.HTTPConnection
        if target.tls:
            # The context the socket was wrapped with, so that the connection builds no other.
            connection = http.client.HTTPSConnection(target.host, target.port, context=context)
        else:
            connection = http.client.HTTPConnection(target.host, target.port)
        # An application can turn on http.client's debug output for every connection, which
        # prints each request, x-api-key and body included.
        connection.set_debuglevel(0)
        connection.response_class = _Response
        connection.sock = _DeadlineSocket(sock, deadline, limit + _HEADROOM)
        try:
            response = _request(connection, target.prefix + path, headers, body)
            if response.status == 101:
                raise ConnectionFailed("101 Switching Protocols")
            # The first of a repeated header counts.
            answer_headers: dict[str, str] = {}
            for name, value in response.getheaders():
                answer_headers.setdefault(name.lower(), value)
            declared = response.length
            if declared is not None and declared > limit:
                return Answer(response.status, answer_headers, None)
            try:
                data = _read_body(response, limit)
            except _TooMuch:
                data = None
            if data is not None and declared is not None and len(data) < declared:
                # read(amt) returns what came before the connection closed, without raising
                # IncompleteRead as read() does.
                raise ConnectionFailed("http.client.IncompleteRead")
            return Answer(response.status, answer_headers, data)
        except TimedOut:
            raise TimedOut from None
        except _TooMuch:
            # The connection carried more than the room before the headers ended, as an endless
            # run of interim answers does. The name is the one http.client gives an answer with
            # too many headers.
            raise ConnectionFailed("http.client.HTTPException") from None
        except OSError as error:
            if _ran_out(error):
                raise TimedOut from None
            raise ConnectionFailed(_name(error)) from None
        except (http.client.HTTPException, ValueError, OverflowError) as error:
            # Some versions of http.client read a chunk whose size line is negative with a read of
            # that size, which raises ValueError below -1, and OverflowError when the number is
            # too long.
            raise ConnectionFailed(_name(error)) from None
    finally:
        sock.close()


def _request(
    connection: http.client.HTTPConnection, path: str, headers: Mapping[str, str], body: bytes
) -> http.client.HTTPResponse:
    try:
        connection.request("POST", path, body=body, headers=dict(headers))
    except TimedOut:
        raise
    except OSError as error:
        if _ran_out(error):
            raise
        # A server can answer before it has read the whole body, for example with 413 for a body
        # that is too large, and close the connection. An answer that arrived before the
        # connection was reset can still be read.
        try:
            return connection.getresponse()
        except (TimedOut, _TooMuch):
            raise
        except OSError as late:
            if _ran_out(late):
                raise
            raise ConnectionFailed(_name(error)) from None
        except http.client.HTTPException:
            raise ConnectionFailed(_name(error)) from None
    return connection.getresponse()


def _read_body(response: http.client.HTTPResponse, limit: int) -> bytes | None:
    """The body, or None when it is larger than limit."""
    parts: list[bytes] = []
    size = 0
    while True:
        chunk = response.read(min(_CHUNK, limit + 1 - size))
        if not chunk:
            return b"".join(parts)
        parts.append(chunk)
        size += len(chunk)
        if size > limit:
            return None


def _left(deadline: float) -> float:
    """The seconds left before the deadline. Raises TimedOut when none are."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimedOut
    return left


def _connect(target: Target, context: ssl.SSLContext | None, deadline: float) -> socket.socket:
    """A socket connected to the target, with TLS when the target uses it."""
    addresses = _resolve(target.host, target.port, deadline)
    sock: socket.socket | None = None
    last = "OSError"
    for family, kind, protocol, _, address in addresses:
        try:
            candidate = socket.socket(family, kind, protocol)
        except OSError as error:
            # Such as when the process has no file descriptor left.
            last = _name(error)
            continue
        try:
            candidate.settimeout(_left(deadline))
            candidate.connect(address)
        except TimedOut:
            candidate.close()
            raise TimedOut from None
        except OSError as error:
            candidate.close()
            if _ran_out(error):
                raise TimedOut from None
            # Refused, unreachable, or given up on by the system: the next address may answer.
            last = _name(error)
            continue
        except BaseException:
            # A KeyboardInterrupt or a SystemExit ends the attempt here.
            candidate.close()
            raise
        sock = candidate
        break
    if sock is None:
        raise ConnectionFailed(last)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if target.tls:
            assert context is not None
            sock.settimeout(_left(deadline))
            # The handshake's own timeout covers the whole handshake, not each read in it.
            sock = context.wrap_socket(sock, server_hostname=target.host)
    except TimedOut:
        sock.close()
        raise TimedOut from None
    except OSError as error:
        sock.close()
        if _ran_out(error):
            raise TimedOut from None
        raise ConnectionFailed(_name(error)) from None
    except BaseException:
        sock.close()
        raise
    return sock


def _resolve(host: str, port: int, deadline: float) -> list[Any]:
    """The addresses of the host, resolved in a worker thread so that the deadline holds."""
    try:
        # An IP address needs no lookup.
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except (OSError, UnicodeError):
        pass
    slots = _RESOLVING
    if not slots.acquire(timeout=_left(deadline)):
        raise TimedOut
    outcome: list[Any] = []
    done = threading.Event()

    def work() -> None:
        try:
            outcome.append(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except (OSError, UnicodeError) as error:
            outcome.append(_name(error))
        finally:
            slots.release()
            done.set()

    try:
        _start(work)
    except RuntimeError as error:
        # The process cannot start another thread.
        slots.release()
        raise ConnectionFailed(_name(error)) from None
    if not done.wait(_left(deadline)):
        raise TimedOut
    if not outcome or isinstance(outcome[0], str) or not outcome[0]:
        raise ConnectionFailed(outcome[0] if outcome and isinstance(outcome[0], str) else "socket.gaierror")
    return list(outcome[0])


def _start(work: Callable[[], None]) -> None:
    """Starts the work in a daemon thread, which does not hold up the end of the process, or in an
    ordinary thread where daemon threads are refused, as in an isolated subinterpreter."""
    try:
        threading.Thread(target=work, name="lexq-resolve", daemon=True).start()
    except RuntimeError:
        threading.Thread(target=work, name="lexq-resolve").start()


class _DeadlineSocket:
    """The connected socket as http.client sees it: each send and each read gets the time left
    before the deadline, and the reads stop at a number of bytes."""

    def __init__(self, sock: socket.socket, deadline: float, room: int) -> None:
        self._sock = sock
        self._deadline = deadline
        self._room = room

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            self._sock.settimeout(_left(self._deadline))
            sent = self._sock.send(view)
            view = view[sent:]

    def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError(f"unsupported mode {mode!r}")
        return io.BufferedReader(_DeadlineReader(self._sock, self._deadline, self._room))

    def close(self) -> None:
        # http.client closes its socket as soon as it sees an answer that ends the connection,
        # and goes on reading the body through the file from makefile(). So this leaves the
        # socket open, and send() closes it once the answer is read.
        pass


class _DeadlineReader(io.RawIOBase):
    def __init__(self, sock: socket.socket, deadline: float, room: int) -> None:
        self._sock = sock
        self._deadline = deadline
        self._room = room

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        self._sock.settimeout(_left(self._deadline))
        # One byte past the room, so that a connection that carries too much is told from one
        # that ends exactly there.
        count = self._sock.recv_into(buffer, min(len(buffer), self._room + 1))
        self._room -= count
        if self._room < 0:
            raise _TooMuch
        return count
