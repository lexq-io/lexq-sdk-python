"""Whether a call sends another attempt after a failed one, and how long it waits first."""

import datetime
import math
import re
from collections.abc import Callable

from . import _contract

# The codes the retry table names. The client branches on these and no others, and a code
# wins over the status it came with.
KEY_IN_USE = "I-002"
KEY_SPENT = "I-001"
QUOTA_EXCEEDED = "B-008"
ACTION_FAILED = "P-003"

_NEVER_RETRIED = frozenset({KEY_SPENT, QUOTA_EXCEEDED, ACTION_FAILED})
# LexQ may have run the decision of an attempt that got one of these.
_MAY_HAVE_RUN_STATUSES = frozenset({502, 504})

Uniform = Callable[[float, float], float]
"""Draws a random number between two bounds, both included, as random.uniform does."""

_SECONDS = re.compile(r"[0-9]+")
_DAY = "(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)"
_MONTH = "(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
_TIME = "([0-9]{2}):([0-9]{2}):([0-9]{2})"
# IMF-fixdate, such as Sun, 06 Nov 1994 08:49:37 GMT.
_IMF_FIXDATE = re.compile(_DAY + ", ([0-9]{2}) " + _MONTH + " ([0-9]{4}) " + _TIME + " GMT")
# The RFC 850 form, such as Sunday, 06-Nov-94 08:49:37 GMT.
_RFC_850 = re.compile(
    "(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday), ([0-9]{2})-"
    + _MONTH
    + "-([0-9]{2}) "
    + _TIME
    + " GMT"
)
# The asctime form, such as Sun Nov  6 08:49:37 1994.
_ASCTIME = re.compile(_DAY + " " + _MONTH + " ([0-9]{2}| [0-9]) " + _TIME + " ([0-9]{4})")
_MONTHS = "JanFebMarAprMayJunJulAugSepOctNovDec"
_EPOCH_DAY = datetime.date(1970, 1, 1).toordinal()


def may_have_run(status: int | None, error_code: str | None) -> bool:
    """Whether LexQ may have run the decision of a failed attempt: the attempt timed out, its
    connection failed, or it got a 502 or 504 whose code no row of the retry table names."""
    if status is None:
        return True
    return status in _MAY_HAVE_RUN_STATUSES and error_code != KEY_IN_USE and error_code not in _NEVER_RETRIED


def wait(
    status: int | None,
    error_code: str | None,
    retry_after: str | None,
    failed_attempts: int,
    now: float,
    uniform: Uniform,
    used_the_one_retry: bool,
) -> float | None:
    """The seconds to wait before the next attempt, or None when the failure is not retried.

    status is None when no answer came back: the attempt timed out or its connection failed.
    now is the time in seconds since 1970, for a Retry-After that holds a date. A call resends
    an attempt for which may_have_run() is true only once: used_the_one_retry says whether it
    already has.
    """
    if may_have_run(status, error_code):
        return None if used_the_one_retry else _backoff(failed_attempts, uniform)
    if error_code == KEY_IN_USE:
        return _within(_contract.KEY_IN_USE_WAIT, uniform)
    if error_code in _NEVER_RETRIED:
        return None
    if status == 503:
        return _backoff(failed_attempts, uniform)
    if status == 429:
        asked = None if retry_after is None else seconds_asked(retry_after, now)
        return _within(_contract.RATE_LIMIT_WAIT, uniform) if asked is None else asked
    return None


def seconds_asked(value: str, now: float) -> float | None:
    """The wait a Retry-After value asks for, in seconds from now: a whole number of seconds, or
    an HTTP date in any of the three forms RFC 9110 has a recipient accept. A date in the past
    asks for no wait. A value in none of these forms gives None."""
    text = value.strip(" \t")
    if _SECONDS.fullmatch(text):
        digits = text.lstrip("0") or "0"
        # So many seconds are past any deadline, and int() refuses more than 4,300 digits.
        return math.inf if len(digits) > 18 else float(int(digits))
    at = _epoch_second(text, now)
    if at is None:
        return None
    return max(0.0, at - now)


def _epoch_second(text: str, now: float) -> int | None:
    """The date as seconds since 1970 in UTC, or None when it is in none of the three forms."""
    if match := _IMF_FIXDATE.fullmatch(text):
        day, month, year, first = int(match[1]), _month(match[2]), int(match[3]), 4
    elif match := _RFC_850.fullmatch(text):
        day, month, year, first = int(match[1]), _month(match[2]), _full_year(int(match[3]), now), 4
    elif match := _ASCTIME.fullmatch(text):
        month, day, year, first = _month(match[1]), int(match[2]), int(match[6]), 3
    else:
        return None
    hour, minute, second = int(match[first]), int(match[first + 1]), int(match[first + 2])
    # RFC 9110 allows 60 for a leap second.
    if hour > 23 or minute > 59 or second > 60:
        return None
    try:
        days = datetime.date(year, month, day).toordinal() - _EPOCH_DAY
    except ValueError:
        return None
    return days * 86_400 + hour * 3_600 + minute * 60 + second


def _full_year(two_digits: int, now: float) -> int:
    """The year of a two-digit RFC 850 year. RFC 9110 has a recipient read a year that appears to
    be more than 50 years in the future as the most recent past year with the same last two
    digits."""
    this_year = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).year
    year = this_year - this_year % 100 + two_digits
    return year - 100 if year > this_year + 50 else year


def _month(name: str) -> int:
    return _MONTHS.index(name) // 3 + 1


def _backoff(failed_attempts: int, uniform: Uniform) -> float:
    return _within(_contract.BACKOFF[failed_attempts - 1], uniform)


def _within(bounds: _contract.Range, uniform: Uniform) -> float:
    """A random time in the range, in seconds. The random part keeps many clients from retrying
    at the same moment."""
    return uniform(bounds.min_ms, bounds.max_ms) / 1000
