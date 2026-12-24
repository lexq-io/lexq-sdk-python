"""One HTTP attempt within a deadline: take a connection the client kept from an earlier answer,
or resolve the host and connect, then send the request and read the answer, with every step cut
to the time the attempt has left.

http.client applies a socket's timeout to one read at a time, so a server that sends one byte
just inside the timeout can hold an attempt open for far longer. Here every read and every send
gets the time left before the deadline, and none starts once that time is gone. The host name
is resolved in a worker thread, because socket.getaddrinfo takes no timeout.
"""

import http.client
import io
import os
import re
import socket
import ssl
import threading
import time
import weakref
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple


class Unanswered(Exception):
    """The attempt ended without a whole answer. connected says whether it had an open connection by
    then."""

    connected = False


class TimedOut(Unanswered):
    """The attempt's deadline passed before the answer was whole."""


class ConnectionFailed(Unanswered):
    """The attempt could not connect, the connection broke before the answer was whole, or what
    came back was not an answer the client can read. name says what kind of failure it was and
    quotes nothing that came over the network: the class of the error behind it, such as
    ConnectionRefusedError, or 101 Switching Protocols for an answer that switches protocols."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


# The longest line http.client reads, here a chunk's size line.
_MAX_LINE = 65536
# A chunk size: hexadecimal digits and nothing else, after any leading zeros at most 16 of them,
# which fit in 64 bits.
_CHUNK_SIZE = re.compile(rb"0*[0-9A-Fa-f]{1,16}")
# The value of a Keep-Alive header's timeout parameter, such as 5 in "timeout=5, max=100".
# _keep_for drops its leading zeros and passes over one that is too long: a pattern that did both
# with a plain 0* in front of the digits would backtrack over each zero of a long run that ends
# badly.
_KEEP_ALIVE_TIMEOUT = re.compile(r"(?:^|[\s,;])timeout\s*=\s*([0-9]++)(?=$|[\s,;])", re.IGNORECASE)


class _Response(http.client.HTTPResponse):
    """An answer whose chunk sizes are read as hexadecimal digits only, read past every 1xx
    answer before it except a 101. http.client skips a 100 itself, and returns any other 1xx as
    if it were the final answer."""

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

    def _read_next_chunk_size(self) -> int:
        # http.client reads a size line with int(line, 16), which also takes -1, +1, and 1_0.
        # Python 3.11.18 and 3.13.12 then read a chunk of size -1 until the connection closes.
        line = self.fp.readline(_MAX_LINE + 1)
        if len(line) > _MAX_LINE:
            raise http.client.LineTooLong("chunk size")
        # The chunk extensions after a semicolon, and the white space before them, are not the
        # size.
        size = line.split(b";", 1)[0].rstrip(b" \t\r\n")
        if not _CHUNK_SIZE.fullmatch(size):
            # http.client closes the answer too, since it no longer knows where the next chunk
            # starts, and reads the ValueError as an IncompleteRead.
            self._close_conn()  # type: ignore[attr-defined]
            raise ValueError("chunk size")
        return int(size, 16)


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
# How many lookups may run at once. A lookup that hangs holds its thread until the system gives
# up on it, so without a cap, calls during a DNS outage would pile up threads.
_MAX_RESOLVING = 16
_RESOLVING = threading.BoundedSemaphore(_MAX_RESOLVING)
# How long a kept connection may go unused before the client stops using it. LexQ closed an
# unused connection after 60 seconds on 2026-12-03, so half that leaves time for its close to
# arrive before the client would send on the connection. An answer whose Keep-Alive header gives
# a shorter time gets half of that time instead.
_IDLE_LIMIT = 30.0
# How many unused connections one client keeps. Beyond this, a connection given back closes the
# one unused longest.
_MAX_IDLE = 64


def _forget_resolutions() -> None:
    # In a forked child, the slots that the parent's running lookups hold stay taken, because the
    # threads that would give them back do not exist there.
    global _RESOLVING
    _RESOLVING = threading.BoundedSemaphore(_MAX_RESOLVING)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_resolutions)


class _Kept(NamedTuple):
    """An unused connection: the socket, the time.monotonic() at which its last answer ended, and
    how long it may go unused."""

    sock: socket.socket
    since: float
    limit: float


class Pool:
    """The connections one client keeps open between attempts, all to the one host it calls."""

    def __init__(self) -> None:
        # Each process's lock and unused connections, oldest first, by process ID.
        self._kept: dict[int, tuple[threading.Lock, list[_Kept]]] = {}
        # The connections close when the pool goes away, not whenever the garbage collector gets
        # to each socket.
        weakref.finalize(self, _close_kept, self._kept)
        _POOLS.add(self)

    def _mine(self) -> tuple[threading.Lock, list[_Kept]]:
        """This process's lock and unused connections.

        A forked child starts with none. The connections it inherits are also its parent's, and
        two processes that send on one connection read each other's answers, or corrupt the TLS
        stream. Going by the process ID covers a fork that C code makes without Python's at-fork
        handlers, and a new lock covers one a thread of the parent held when the process forked.
        Closing an inherited socket closes the child's handle only, so the parent keeps its
        connection.
        """
        pid = os.getpid()
        mine = self._kept.get(pid)
        if mine is None:
            mine = self._kept.setdefault(pid, (threading.Lock(), []))
            for other in [key for key in list(self._kept) if key != pid]:
                inherited = self._kept.pop(other, None)
                if inherited is not None:
                    for kept in inherited[1]:
                        kept.sock.close()
        return mine

    def take(self) -> socket.socket | None:
        """The most recently used connection that is still open and was not unused for too
        long, or None. The connections passed over are closed."""
        lock, idle = self._mine()
        while True:
            with lock:
                if not idle:
                    return None
                kept = idle.pop()
            if time.monotonic() - kept.since < kept.limit and _usable(kept.sock):
                return kept.sock
            kept.sock.close()

    def give(self, sock: socket.socket, limit: float) -> None:
        """Keeps a connection whose answer was read to its end, for a later attempt within limit
        seconds."""
        lock, idle = self._mine()
        now = time.monotonic()
        dropped: list[socket.socket] = []
        with lock:
            while idle and (now - idle[0].since >= idle[0].limit or len(idle) >= _MAX_IDLE):
                dropped.append(idle.pop(0).sock)
            idle.append(_Kept(sock, now, limit))
        for old in dropped:
            old.close()

    def clear(self, before: float) -> None:
        """Closes every kept connection whose last answer ended before the time.monotonic() value
        before. One that came back later carried an answer since then."""
        lock, idle = self._mine()
        with lock:
            stale = [kept.sock for kept in idle if kept.since < before]
            idle[:] = [kept for kept in idle if kept.since >= before]
        for sock in stale:
            sock.close()


_POOLS: "weakref.WeakSet[Pool]" = weakref.WeakSet()


def _close_kept(kept: dict[int, tuple[threading.Lock, list[_Kept]]]) -> None:
    entries = list(kept.values())
    kept.clear()
    for _, idle in entries:
        for each in idle:
            each.sock.close()


def _forget_connections() -> None:
    # In a child forked through os.fork(), nothing kept belongs to the child, whatever its process
    # ID says: in a new PID namespace it can equal the parent's. Its copies close at once.
    for pool in list(_POOLS):
        _close_kept(pool._kept)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_connections)


def _usable(sock: socket.socket) -> bool:
    """Whether a kept connection can carry another request: since its last answer, LexQ has
    neither closed it nor sent anything on it, not even a part of a TLS record. A read that does
    not wait tells which."""
    try:
        sock.setblocking(False)
        try:
            # The bytes under TLS, not what TLS makes of them: a TLS read would take in a part
            # of a record and report nothing.
            socket.socket.recv(sock, 1, socket.MSG_PEEK)
        except BlockingIOError:
            # Nothing came, but the last TLS record can hold more than the answer.
            return not (isinstance(sock, ssl.SSLSocket) and sock.pending())
        finally:
            sock.setblocking(True)
    except OSError:
        return False
    # The read returned the end of the connection, or bytes that no request asked for.
    return False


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
    pool: Pool,
    path: str,
    headers: Mapping[str, str],
    body: bytes,
    deadline: float,
    limit: int,
    fresh: bool,
) -> Answer:
    """POSTs the body and returns the answer, reading at most limit bytes of its body.

    The request goes on a connection from the pool when one is open and fresh is False, and on a
    new one otherwise. The connection goes back to the pool when the whole request went out, the
    answer was read to the end that its framing sets, no read took in more than that, it does not
    close the connection, and no Keep-Alive header gives a timeout of 0. The deadline is a
    time.monotonic() value. Interim answers before the final one, 100 and 102 to 199, are skipped.
    Raises TimedOut when the deadline passes first, and ConnectionFailed when the host cannot be
    resolved or reached, TLS fails, the connection breaks, it carries something that is not HTTP,
    or the answer is a 101, which switches protocols.
    """
    taken = time.monotonic()
    kept = None if fresh else pool.take()
    sock = kept if kept is not None else _connect(target, context, deadline)
    keep_for = 0.0
    answered = False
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
        wire = _DeadlineSocket(sock, deadline)
        connection.sock = wire
        try:
            response, whole = _request(connection, target.prefix + path, headers, body)
            if response.status == 101:
                raise ConnectionFailed("101 Switching Protocols")
            # The first of a repeated header counts.
            answer_headers: dict[str, str] = {}
            for name, value in response.getheaders():
                answer_headers.setdefault(name.lower(), value)
            declared = response.length
            if declared is not None and declared > limit:
                answered = True
                return Answer(response.status, answer_headers, None)
            data = _read_body(response, limit)
            if data is not None and declared is not None and len(data) < declared:
                # read(amt) returns what came before the connection closed, without raising
                # IncompleteRead as read() does.
                raise ConnectionFailed("http.client.IncompleteRead")
            # http.client closes the answer once it has read the end that Content-Length or the
            # last chunk sets. An answer without either ends when the connection closes, and
            # will_close says so.
            if whole and data is not None and response.isclosed() and not response.will_close and not wire.excess:
                keep_for = _keep_for(response.headers.get_all("Keep-Alive") or [])
            answered = True
            return Answer(response.status, answer_headers, data)
        except TimedOut:
            raise TimedOut from None
        except OSError as error:
            if _ran_out(error):
                raise TimedOut from None
            raise ConnectionFailed(_name(error)) from None
        except (http.client.HTTPException, ValueError, OverflowError) as error:
            # A malformed answer can make http.client raise ValueError or OverflowError, as a
            # negative chunk size did before _Response read chunk sizes itself.
            raise ConnectionFailed(_name(error)) from None
    except Unanswered as unanswered:
        unanswered.connected = True
        raise
    finally:
        if keep_for > 0:
            pool.give(sock, keep_for)
        else:
            sock.close()
        if kept is not None and not answered:
            # A kept connection that fails, as one does after LexQ or a network device in between
            # dropped it without closing it, says that the connections unused for longer may be as
            # dead. The next call opens a new connection, after a new lookup of the host, unless
            # another came back since.
            pool.clear(before=taken)


def _keep_for(keep_alive: list[str]) -> float:
    """How long a connection may go unused before the client stops using it: _IDLE_LIMIT, or half
    the shortest time that the answer's Keep-Alive headers say the server keeps it open, if that
    is less."""
    shortest = _IDLE_LIMIT
    for value in keep_alive:
        for digits in _KEEP_ALIVE_TIMEOUT.findall(value):
            significant = digits.lstrip("0") or "0"
            # Nine digits are more seconds than 30 already, so a longer number changes nothing. It
            # never reaches int(), which refuses more than 4,300 digits by default.
            if len(significant) <= 9:
                shortest = min(shortest, int(significant) / 2)
    return shortest


def _request(
    connection: http.client.HTTPConnection, path: str, headers: Mapping[str, str], body: bytes
) -> tuple[http.client.HTTPResponse, bool]:
    """The answer, and whether the whole request went out before it."""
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
            return connection.getresponse(), False
        except TimedOut:
            raise
        except OSError as late:
            if _ran_out(late):
                raise
            raise ConnectionFailed(_name(error)) from None
        except http.client.HTTPException:
            raise ConnectionFailed(_name(error)) from None
    return connection.getresponse(), True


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
    """The connected socket as http.client sees it during one attempt: each send and each read
    gets the time left before the attempt's deadline."""

    # Whether a read for the answer took in something behind it.
    excess = False

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def sendall(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            self._sock.settimeout(_left(self._deadline))
            sent = self._sock.send(view)
            view = view[sent:]

    def makefile(self, mode: str, *args: Any, **kwargs: Any) -> io.BufferedReader:
        if mode != "rb":
            raise ValueError(f"unsupported mode {mode!r}")
        return _AnswerFile(_DeadlineReader(self._sock, self._deadline), self)

    def close(self) -> None:
        # http.client closes its socket as soon as it sees an answer that ends the connection,
        # and goes on reading the body through the file from makefile(). So this leaves the
        # socket open, and send() closes it or keeps it once the answer is read.
        pass


class _DeadlineReader(io.RawIOBase):
    # Set to read nothing more from the socket.
    ended = False

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        if self.ended:
            return 0
        self._sock.settimeout(_left(self._deadline))
        return self._sock.recv_into(buffer)


class _AnswerFile(io.BufferedReader):
    """The file that http.client reads an answer from, and closes at the end of the answer. It reads
    ahead, so what came in behind the answer can be in its buffer, where _usable() cannot see it."""

    def __init__(self, source: _DeadlineReader, wire: _DeadlineSocket) -> None:
        super().__init__(source)
        self._source = source
        self._wire = wire

    def close(self) -> None:
        if not self.closed:
            # peek() reads from the source when the buffer is empty.
            self._source.ended = True
            self._wire.excess = bool(self.peek(1))
        super().close()
