"""The circuit breaker: it counts calls, opens when enough fail in a row, and after a cool-down
lets one trial call through."""

import os
import threading
import time
import weakref
from collections.abc import Callable


class Ticket:
    """A call's permission to go through the breaker. trial is True for the one call that tests
    LexQ after the cool-down."""

    __slots__ = ("trial",)

    def __init__(self, trial: bool) -> None:
        self.trial = trial


class Breaker:
    """Safe to share between threads: every change happens under one lock."""

    def __init__(self, threshold: int, cooldown: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._threshold = threshold
        self._cooldown = cooldown
        self._clock = clock
        self._lock = threading.Lock()
        self._count = 0
        # The clock reading when the breaker last opened, or None while it is closed.
        self._opened_at: float | None = None
        self._trial_running = False
        _BREAKERS.add(self)

    def enter(self) -> Ticket | None:
        """A ticket for a call that may go through, or None when the breaker is open."""
        with self._lock:
            if self._opened_at is None:
                return Ticket(trial=False)
            if self._trial_running or self._clock() - self._opened_at < self._cooldown:
                return None
            self._trial_running = True
            return Ticket(trial=True)

    def counted(self, ticket: Ticket) -> None:
        """The call ended with the fallback because the deadline ran out, or its last attempt
        timed out, could not connect, lost its connection, got back something other than an HTTP
        answer the client can read, or got a 5xx other than P-003."""
        with self._lock:
            if ticket.trial:
                self._trial_running = False
                self._opened_at = self._clock()
                return
            self._count += 1
            if self._opened_at is None and self._count >= self._threshold:
                self._opened_at = self._clock()

    def answered(self, ticket: Ticket) -> None:
        """The call got a response and was not counted: the count goes back to zero, and a trial
        closes the breaker."""
        with self._lock:
            self._count = 0
            if ticket.trial:
                self._trial_running = False
                self._opened_at = None

    def release(self, ticket: Ticket) -> None:
        """The call sent nothing, or was interrupted: the count stays, and a trial is free again
        for a later call."""
        if ticket.trial:
            with self._lock:
                self._trial_running = False


# Every breaker in the process. A child process starts with only the thread that forked it, so a
# trial that another thread was running would never end there, and a lock that another thread
# held would never be released. The child frees both.
_BREAKERS: "weakref.WeakSet[Breaker]" = weakref.WeakSet()


def _free_after_fork() -> None:
    for breaker in list(_BREAKERS):
        breaker._lock = threading.Lock()
        breaker._trial_running = False


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_free_after_fork)
