"""The LexQ client: execute, with the four safeguards of the specification."""

import math
import random
import re
import ssl
import sys
import time
import urllib.parse
import uuid
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, TypeVar

from . import _contract, _http, _json, _retry, _text
from ._breaker import Breaker, Ticket
from ._errors import Attempt, LexqError
from ._result import DecisionResult, FallbackResult, NotADecision, decision

T = TypeVar("T")

_API_PATH = "/api/v1/execution/groups/"
# The repository name, a slash, and the version of this package.
_USER_AGENT = "lexq-sdk-python/" + _contract.PACKAGE_VERSION
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
# Where the API key would reach every user, by sys.platform.
_REFUSED_PLATFORMS = {
    "emscripten": "in a web page, the API key would reach every user of the page",
    "ios": "on iOS, the API key would reach every user of the app",
    "tvos": "on tvOS, the API key would reach every user of the app",
    "visionos": "on visionOS, the API key would reach every user of the app",
    "watchos": "on watchOS, the API key would reach every user of the app",
    "android": "on Android, the API key would reach every user of the app",
}
_API_KEY = re.compile("[\x21-\x7e]+")
_PRINTABLE_ASCII = re.compile("[\x20-\x7e]+")
_SURROGATE = re.compile("[\U0000d800-\U0000dfff]")
# LexQ's codes look like P-015 or I-002. A value that is not a short token, such as text with a
# line break, is not kept as a code.
_ERROR_CODE = re.compile("[A-Za-z0-9_-]{1,%d}" % _contract.MAX_ERROR_CODE_LENGTH)
# LexQ's trace IDs are UUIDs. As with a code, a value that is not a short token is not kept.
_TRACE_ID = re.compile("[A-Za-z0-9_-]{1,%d}" % _contract.MAX_TRACE_ID_LENGTH)
# What a base URL can hold. http.client refuses the rest in a request line.
_URL = re.compile("[\x21-\x7e]+")

_MAX_SECONDS = 86_400

_REDIRECT = ", a redirect, which the client does not follow"
_TOO_LARGE = f" with a body larger than {_contract.MAX_RESPONSE_BYTES} bytes"
_NOT_JSON = " with a body that is not JSON"
_NOT_AN_OBJECT = " with JSON that is not an object"
_SUCCESS_WITHOUT_2XX = " with result SUCCESS, which only a 2xx status can carry"
_SUCCESS_WITHOUT_DATA = " with result SUCCESS but no data"
_NO_SUCCESS = " without result SUCCESS"


class LexqClient:
    """Calls the LexQ execution API. A service creates one client and shares it: one client is
    safe to call from many threads at once, and those calls share its circuit breaker.

    Times are in seconds. The deadline covers every attempt of a call and every wait between
    attempts. Each attempt also has its own timeout, cut to the time the deadline leaves. With
    retries off, a call makes one attempt, which has the whole deadline.
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = _contract.BASE_URL,
        deadline: float = _contract.DEADLINE_MS / 1000,
        attempt_timeout: float = _contract.ATTEMPT_TIMEOUT_MS / 1000,
        retries: bool = True,
        breaker: bool = True,
        breaker_threshold: int = _contract.BREAKER_THRESHOLD,
        breaker_cooldown: float = _contract.BREAKER_COOLDOWN_MS / 1000,
    ) -> None:
        try:
            self._configure(
                api_key, base_url, deadline, attempt_timeout, retries, breaker, breaker_threshold, breaker_cooldown
            )
            return
        except Exception as error:
            # The error leaves without the frames it passed through, which hold the API key and
            # the base URL, and a base URL can carry credentials. A traceback keeps the local
            # variables of every frame, and tools that report errors can record them.
            problem = error.with_traceback(None)
            problem.__cause__ = problem.__context__ = None
        del api_key, base_url
        self.__dict__.clear()
        raise problem

    def _configure(
        self,
        api_key: str,
        base_url: str,
        deadline: float,
        attempt_timeout: float,
        retries: bool,
        breaker: bool,
        breaker_threshold: int,
        breaker_cooldown: float,
    ) -> None:
        refused = _REFUSED_PLATFORMS.get(sys.platform)
        if refused is not None:
            raise RuntimeError(f"LexqClient runs on a server only: {refused}")
        if not isinstance(api_key, str):
            raise TypeError("api_key must be a str")
        if not _API_KEY.fullmatch(api_key):
            raise ValueError("api_key must be a LexQ API key: printable ASCII with no spaces")
        self._api_key = str.__str__(api_key)
        self._target = _target(base_url)
        self._deadline = _seconds("deadline", deadline)
        self._attempt_timeout = _seconds("attempt_timeout", attempt_timeout)
        self._retries = _flag("retries", retries)
        if _flag("breaker", breaker):
            self._breaker: Breaker | None = Breaker(
                _threshold(breaker_threshold), _seconds("breaker_cooldown", breaker_cooldown)
            )
        else:
            _threshold(breaker_threshold)
            _seconds("breaker_cooldown", breaker_cooldown)
            self._breaker = None
        self._context = ssl.create_default_context() if self._target.tls else None
        if self._context is not None:
            # create_default_context() writes the secrets of every TLS session to the file that
            # SSLKEYLOGFILE names, and with them a packet capture shows x-api-key and the facts.
            self._context.keylog_filename = None  # type: ignore[assignment]
        # The connections kept between calls, which every thread that calls this client shares.
        self._pool = _http.Pool()
        # What the client waits with, draws its waits from, and reads a Retry-After date against.
        self._sleep: Callable[[float], None] = time.sleep
        self._uniform: _retry.Uniform = random.uniform
        self._now: Callable[[], float] = time.time

    def execute(
        self,
        group_id: str,
        facts: Mapping[str, Any],
        *,
        fallback: Callable[[LexqError], T],
        contexts: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        deadline: float | None = None,
        retries: bool | None = None,
    ) -> DecisionResult | FallbackResult[T]:
        """Sends the facts to the group and returns LexQ's decision, or the value the fallback
        returns when the call fails.

        The fallback receives a LexqError and returns the caller's own value. It runs for every
        failure, outside the deadline, and execute raises any exception it raises.
        Arguments of the wrong type raise TypeError, and arguments out of range ValueError,
        before anything is sent. A refused idempotency_key, or a refused value in the facts or
        contexts, goes to the fallback as invalid_input. Every attempt of a call sends the same
        Idempotency-Key and the same bytes. Without an idempotency_key, the client generates a
        key for the call. A KeyboardInterrupt or SystemExit passes through without the
        fallback. The README says what each of these means for a caller.
        """
        path = _API_PATH + _group_path(group_id)
        if not issubclass(type(facts), Mapping):
            raise TypeError("facts must be a mapping")
        if contexts is not None and not issubclass(type(contexts), Mapping):
            raise TypeError("contexts must be a mapping or None")
        if not callable(fallback):
            raise TypeError("fallback must be callable")
        if idempotency_key is not None and not isinstance(idempotency_key, str):
            raise TypeError("idempotency_key must be a str or None")
        limit = self._deadline if deadline is None else _seconds("deadline", deadline)
        retrying = self._retries if retries is None else _flag("retries", retries)

        if idempotency_key is None:
            key = str(uuid.uuid4())
        else:
            key = str.__str__(idempotency_key)
            problem = _key_problem(key)
            if problem is not None:
                # The error leaves the key out: such a key can hold a line break.
                refused = LexqError(problem, reason="invalid_input")
                refused.__cause__ = ValueError(problem)
                return _fall_back(fallback, refused)
        body = _body(facts, contexts)
        if isinstance(body, str):
            unsendable = LexqError(body, reason="invalid_input", idempotency_key=key)
            # A new error with the same message, not the refusal itself: its traceback and the
            # error before it hold frames that hold the facts, which an error never carries.
            unsendable.__cause__ = _json.UnsendableValueError(body)
            return _fall_back(fallback, unsendable)

        breaker = self._breaker
        if breaker is None:
            ending = self._attempts(path, body, limit, retrying, key)
        else:
            ticket: Ticket | None = None
            recorded = False
            try:
                ticket = breaker.enter()
                if ticket is None:
                    ending = LexqError(
                        "The circuit breaker is open, so the call did not reach LexQ",
                        reason="breaker_open",
                        idempotency_key=key,
                    )
                else:
                    ending = self._attempts(path, body, limit, retrying, key)
                    _record(breaker, ticket, ending)
                    recorded = True
            finally:
                # A KeyboardInterrupt, a SystemExit, or a defect in the client: the count
                # stays, and a trial is free again for a later call.
                if ticket is not None and not recorded:
                    breaker.release(ticket)
        if isinstance(ending, DecisionResult):
            return ending
        return _fall_back(fallback, ending)

    def _attempts(self, path: str, body: bytes, limit: float, retrying: bool, key: str) -> DecisionResult | LexqError:
        """LexQ's decision, or the error the call ends with."""
        # The headers live in this frame only, which is gone when the fallback runs. A traceback
        # of an exception the fallback raises keeps the local variables of execute, and tools
        # that report errors can record them.
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Idempotency-Key": key,
            "User-Agent": _USER_AGENT,
            "x-api-key": self._api_key,
        }
        attempts: list[Attempt] = []
        ends_at = time.monotonic() + limit
        # Whether the call has already resent an attempt that LexQ may have run.
        used_the_one_retry = False
        # Whether the call has lost an open connection. The kept ones may be lost too, and the call
        # has no second retry for that, so each later attempt opens a new connection.
        fresh = False
        while True:
            started = time.monotonic()
            left = ends_at - started
            if left <= 0:
                return _deadline_error(limit, attempts, key)
            attempt_limit = min(self._attempt_timeout, left) if retrying else left
            status: int | None = None
            error_code: str | None = None
            retry_after: str | None = None
            try:
                answer = _http.send(
                    self._target, self._context, self._pool, path, headers, body, started + attempt_limit,
                    _contract.MAX_RESPONSE_BYTES, fresh,
                )
            except _http.TimedOut as late:
                fresh = fresh or late.connected
                attempts.append(Attempt("timeout", None, None, time.monotonic() - started))
                if attempt_limit == left:
                    return _deadline_error(limit, attempts, key)
                failure = LexqError(
                    f"LexQ did not answer within the {_ms(attempt_limit)} ms attempt timeout",
                    reason="timeout", attempts=tuple(attempts), idempotency_key=key,
                )
            except _http.ConnectionFailed as broken:
                fresh = fresh or broken.connected
                attempts.append(Attempt("connection", None, None, time.monotonic() - started))
                failure = LexqError(
                    f"Could not reach LexQ: {broken.name}",
                    reason="connection", attempts=tuple(attempts), idempotency_key=key,
                )
            else:
                read = _read(answer)
                if isinstance(read, DecisionResult):
                    return read
                status, error_code, trace_id, message = read
                retry_after = answer.headers.get("retry-after")
                attempts.append(Attempt("response", status, error_code, time.monotonic() - started))
                failure = LexqError(
                    message, reason="response", status=status, error_code=error_code,
                    attempts=tuple(attempts), idempotency_key=key, trace_id=trace_id,
                )
            if not retrying or len(attempts) >= _contract.MAX_ATTEMPTS:
                return failure
            wait = _retry.wait(
                status, error_code, retry_after, len(attempts), self._now(), self._uniform, used_the_one_retry
            )
            if wait is None or wait >= ends_at - time.monotonic():
                return failure
            if _retry.may_have_run(status, error_code):
                used_the_one_retry = True
            self._sleep(wait)


class _Answered(NamedTuple):
    """An answer that is not a decision: its status, the errorCode and the trace ID the client
    keeps, and the error message."""

    status: int
    error_code: str | None
    trace_id: str | None
    message: str


def _read(answer: _http.Answer) -> DecisionResult | _Answered:
    """LexQ's decision, or what is wrong with the answer."""
    status = answer.status
    redirect = 300 <= status < 400
    if answer.body is None:
        return _Answered(status, None, None, _said(status, None, _REDIRECT if redirect else _TOO_LARGE, None))
    try:
        value = _json.read(answer.body)
    except _json.RefusedShapeError as refused:
        problem = _REDIRECT if redirect else f" with {refused.what}"
        return _Answered(status, None, None, _said(status, None, problem, None))
    except _json.UnreadableJsonError:
        # A load balancer's error page or a wrong host's 404 is HTML.
        return _Answered(status, None, None, _said(status, None, _REDIRECT if redirect else _NOT_JSON, None))
    if not isinstance(value, dict):
        return _Answered(status, None, None, _said(status, None, _REDIRECT if redirect else _NOT_AN_OBJECT, None))
    code = value.get("errorCode")
    error_code = code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else None
    data = value.get("data")
    # Only an answer that reports a failure carries the trace ID of a failed execution.
    trace = data.get("traceId") if value.get("result") == "ERROR" and isinstance(data, dict) else None
    trace_id = trace if isinstance(trace, str) and _TRACE_ID.fullmatch(trace) else None
    text = value.get("message")
    message = text if isinstance(text, str) else None

    def answered(problem: str) -> _Answered:
        return _Answered(status, error_code, trace_id, _said(status, error_code, problem, message))

    if redirect:
        return answered(_REDIRECT)
    succeeded = 200 <= status < 300
    if value.get("result") == "SUCCESS":
        if not succeeded:
            return answered(_SUCCESS_WITHOUT_2XX)
        if not isinstance(data, dict):
            return answered(_SUCCESS_WITHOUT_DATA)
        try:
            return decision(data)
        except NotADecision as problem:
            return answered(f" with result SUCCESS but a decision {problem}")
    if succeeded:
        return answered(_NO_SUCCESS)
    return answered("")


def _said(status: int, error_code: str | None, problem: str, message: str | None) -> str:
    """The error message for an answer: the status, the code, what is wrong, and LexQ's message
    on one line and cut."""
    said = f"LexQ answered {status}"
    if error_code is not None:
        said += " " + error_code
    said += problem
    shown = "" if message is None else _text.one_line(message, _contract.MAX_MESSAGE_LENGTH)
    if shown:
        said += ": " + shown
    return said


def _record(breaker: Breaker, ticket: Ticket, ending: DecisionResult | LexqError) -> None:
    if isinstance(ending, DecisionResult):
        breaker.answered(ticket)
    elif not ending.attempts:
        # The deadline ran out before the first attempt: nothing was sent.
        breaker.release(ticket)
    elif _counted(ending):
        breaker.counted(ticket)
    else:
        breaker.answered(ticket)


def _counted(error: LexqError) -> bool:
    """Whether the call adds one to the breaker's count: it ended as a deadline, timeout, or
    connection failure, or on a 5xx other than P-003."""
    if error.reason in ("deadline", "timeout", "connection"):
        return True
    return error.status is not None and 500 <= error.status < 600 and error.error_code != _retry.ACTION_FAILED


def _deadline_error(limit: float, attempts: list[Attempt], key: str) -> LexqError:
    return LexqError(
        f"LexQ did not answer within the {_ms(limit)} ms deadline",
        reason="deadline", attempts=tuple(attempts), idempotency_key=key,
    )


def _body(facts: Mapping[str, Any], contexts: Mapping[str, Any] | None) -> bytes | str:
    """The request body, or why the client refuses to send it. The refusal ends here, so that
    the fallback runs with no exception in hand that logging.exception() or a bare raise could
    reach."""
    try:
        return _json.write_body(facts, contexts)
    except _json.UnsendableValueError as error:
        return str(error)
    except Exception as error:
        # Raised by the caller's own objects while the client read them, such as a dict that
        # another thread changed. Its message can hold a value from the facts, so only its
        # class is named, and only when that name is a plain one that keeps the line whole.
        cls = type(error)
        module = cls.__module__
        if type(module) is str:
            full = cls.__qualname__ if module == "builtins" else f"{module}.{cls.__qualname__}"
            if _json._PLAIN_TYPE_NAME.fullmatch(full):
                return f"The facts or contexts raised {full} while the client read them"
        return "The facts or contexts raised an exception while the client read them"


def _fall_back(fallback: Callable[[LexqError], T], error: LexqError) -> FallbackResult[T]:
    return FallbackResult(fallback(error), error)


def _ms(seconds: float) -> int:
    return round(seconds * 1000)


def _key_problem(key: str) -> str | None:
    if not key:
        return "idempotency_key is empty"
    if not _PRINTABLE_ASCII.fullmatch(key) or key[0] == " " or key[-1] == " ":
        return (
            "idempotency_key must be printable ASCII with no space at either end, so a header carries"
            " it unchanged. Hash an ID that is not ASCII first"
        )
    return None


def _group_path(group_id: str) -> str:
    """The group ID as one path segment."""
    if not isinstance(group_id, str):
        raise TypeError("group_id must be a str")
    plain = str.__str__(group_id)
    if not plain:
        raise ValueError("group_id is empty")
    if plain in (".", ".."):
        raise ValueError(f'group_id cannot be "{plain}": in a URL it moves the request to another path')
    if _SURROGATE.search(plain):
        # Percent-encoding writes UTF-8, which cannot carry a surrogate code point, paired or not.
        raise ValueError("group_id holds a surrogate code point, which a URL cannot carry")
    return urllib.parse.quote(plain, safe="")


def _target(base_url: str) -> _http.Target:
    if not isinstance(base_url, str):
        raise TypeError("base_url must be a str")
    absolute = "base_url must be an absolute URL, such as https://api.lexq.io"
    if not _URL.fullmatch(base_url):
        raise ValueError(absolute)
    try:
        parts = urllib.parse.urlsplit(base_url)
    except ValueError:
        # An IPv6 address without its closing bracket.
        raise ValueError(absolute) from None
    scheme = parts.scheme.lower()
    host = parts.hostname
    if not scheme or not host:
        raise ValueError(absolute)
    try:
        # socket.getaddrinfo encodes the name the same way, and fails on one such as
        # api..lexq.io, which has an empty label.
        host.encode("idna")
    except UnicodeError:
        raise ValueError("base_url has a host name that is not a valid DNS name") from None
    if scheme != "https" and not (scheme == "http" and host in _LOOPBACK_HOSTS):
        raise ValueError("base_url must use https. Plain http is accepted only for localhost, 127.0.0.1, and [::1]")
    if parts.username is not None or parts.password is not None:
        raise ValueError("base_url must not carry credentials. Pass the API key to LexqClient")
    if "?" in base_url or "#" in base_url:
        raise ValueError("base_url must not have a query or a fragment")
    out_of_range = "base_url must have a port from 1 to 65535"
    try:
        port = parts.port
    except ValueError:
        written = parts.netloc.rpartition(":")[2]
        raise ValueError(out_of_range if written.isascii() and written.isdigit() else absolute) from None
    if port == 0:
        # No server listens there, so every call would fail as if LexQ were down.
        raise ValueError(out_of_range)
    if port is None:
        port = 443 if scheme == "https" else 80
    return _http.Target(host, port, scheme == "https", parts.path.rstrip("/"))


def _seconds(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number of seconds")
    try:
        seconds = float(value)
    except OverflowError:
        seconds = math.inf
    # A day is past any call worth waiting for, and far inside what a socket timeout takes:
    # socket.settimeout() refuses 1e10 seconds.
    if not 0 < seconds <= _MAX_SECONDS:
        raise ValueError(f"{name} must be more than 0 and at most {_MAX_SECONDS} seconds")
    return seconds


def _flag(name: str, value: bool) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be True or False")
    return value


def _threshold(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("breaker_threshold must be an int")
    if value < 1:
        raise ValueError("breaker_threshold must be at least 1")
    return int(value)


__all__ = ["LexqClient"]
