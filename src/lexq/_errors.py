"""The error a fallback receives, and the record of each attempt it lists."""

from dataclasses import dataclass
from typing import Any, Literal

Reason = Literal["breaker_open", "invalid_input", "deadline", "timeout", "connection", "response"]
"""Why a call ended with its fallback."""

Outcome = Literal["timeout", "connection", "response"]
"""How a failed attempt ended: with no whole answer within its timeout, with no connection or a
broken one, or with an answer that is not a decision."""


@dataclass(frozen=True, slots=True)
class Attempt:
    """One failed attempt to reach LexQ. An attempt that got a decision ends the call, so an error
    never lists one."""

    outcome: Outcome
    status: int | None
    """The HTTP status of the answer when the outcome is "response", and None otherwise."""
    error_code: str | None
    """LexQ's errorCode in the answer, or None when it carried none of the form the client
    keeps."""
    duration: float
    """How long the attempt took, in seconds."""


class LexqError(Exception):
    """Why a call ended with its fallback.

    str(error) is one line that never holds the API key, a value from the facts or contexts,
    or a raw response body.
    """

    reason: Reason
    status: int | None
    """The HTTP status of the answer the call ended on when the reason is "response", and None
    otherwise."""
    error_code: str | None
    """LexQ's errorCode in the answer the call ended on, or None."""
    attempts: tuple[Attempt, ...]
    """Every attempt, in order. Empty when nothing was sent."""
    idempotency_key: str | None
    """The key the call used, or None when the client refused the key the caller gave."""
    trace_id: str | None
    """The trace ID in data.traceId of the answer the call ended on, when that answer has result
    ERROR, or None when the call ended without such an answer or the answer has no trace ID of
    the form the client keeps. LexQ sends one when it recorded the failed execution in its
    execution history, except in a 500 that carries C-004. Store it as you would the trace_id
    of a decision."""

    def __init__(
        self,
        message: str,
        *,
        reason: Reason,
        status: int | None = None,
        error_code: str | None = None,
        attempts: tuple[Attempt, ...] = (),
        idempotency_key: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.status = status
        self.error_code = error_code
        self.attempts = tuple(attempts)
        self.idempotency_key = idempotency_key
        self.trace_id = trace_id

    def __reduce__(self) -> tuple[Any, ...]:
        # Exception's own __reduce__ calls the class with the message alone, which the
        # keyword-only arguments refuse.
        return (_restore, (type(self), self.args, self.__dict__))


def _restore(cls: type[LexqError], args: tuple[Any, ...], state: dict[str, Any]) -> LexqError:
    error = Exception.__new__(cls)
    error.args = args
    error.__dict__.update(state)
    return error
