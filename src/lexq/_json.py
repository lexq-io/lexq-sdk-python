r"""Writes the request body and reads response bodies as JSON.

The json module cannot write a Decimal as a JSON number, and it writes NaN and the
infinities, which JSON does not have, so the request body is written here. A response is read
with json.loads, with every number read as a Decimal so that it keeps its digits and exponent.

With the pure-Python implementation of decimal, which differs from the C one in ways such as
calling a subclass's __str__ in to_sci_string() and reading digits with int() in Decimal(),
numbers are written and read with code here, so that they come out as they do with the C
implementation.
"""

import decimal
import json
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from lexq import _contract, _text

# The level of the facts and the contexts: inside the body's outermost braces.
_TOP_LEVEL = 2

# With the C implementation of decimal, a Decimal is written, and every number is read, with
# these decimal contexts and never with the caller's current one, in which capitals set to 0
# would write 1E-7 as 1e-7, and an untrapped InvalidOperation would turn a number out of a
# Decimal's range into NaN.
_WRITING = decimal.Context(capitals=1)
_READING = decimal.Context(traps=[InvalidOperation])

# Whether decimal is the pure-Python implementation, which a Python built without the libmpdec
# library has instead of the C one.
try:
    import _decimal
except ImportError:
    _PURE_DECIMAL = True
else:
    _PURE_DECIMAL = decimal.Decimal is not _decimal.Decimal

# For the pure-Python implementation: a JSON number as json's scanner hands it over, with a
# minus or nothing, the digits before the point, any digits after it, and any exponent.
_JSON_NUMBER = re.compile(r"(-?)([0-9]+)(?:\.([0-9]+))?(?:[eE]([-+]?[0-9]+))?")

# A JSON number of at most this many characters is always in range: its exponent as a Decimal
# and its adjusted exponent have fewer digits than decimal.MAX_EMAX has.
_IN_RANGE_LENGTH = len(str(decimal.MAX_EMAX))

# An exponent written with more than this many digits after its leading zeros is out of range
# whatever the length of the number's fraction, and int() reads this many digits under any limit.
_MAX_EXPONENT_DIGITS = 100

# The name of an ordinary class, such as datetime.datetime.
_PLAIN_TYPE_NAME = re.compile(r"[A-Za-z0-9_.<>]{1,200}")

# What a JSON string cannot hold as it is, and the surrogate code points, which UTF-8 cannot
# carry. JavaScript's JSON.stringify escapes the same characters.
_NEEDS_ESCAPE = re.compile('[\x00-\x1f"\\\\\U0000d800-\U0000dfff]')
_SHORT_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}

# A high surrogate followed by a low one. When the two are sent as escapes, LexQ reads them as
# one character, so the string would not come back as it was sent.
_SURROGATE_PAIR = re.compile("[\U0000d800-\U0000dbff][\U0000dc00-\U0000dfff]")

# An opening or closing bracket, or a string, which can hold brackets. A string with no closing
# quote runs to the end of the body, which json.loads then refuses. The possessive *+ keeps the
# regex engine from holding a place to backtrack to for every escape in a string.
_BRACKET_OR_STRING = re.compile(r'(?P<open>[\[{])|(?P<close>[\]}])|"[^"\\]*(?:\\.[^"\\]*)*+"?', re.DOTALL)


class UnsendableValueError(ValueError):
    """A value in the facts or contexts that the client does not send. The message names where
    the value is, such as facts.items[3], and never quotes the value."""


class UnreadableJsonError(ValueError):
    """A response body that the client cannot read as JSON. The message says what is wrong,
    and never quotes the body."""


class RefusedShapeError(UnreadableJsonError):
    """A JSON response body that the client does not read because of its shape. what names what
    it refused as the client's error message does after "with", such as "a body nested deeper
    than 512 levels", and the message is "Refused", what, and a period."""

    def __init__(self, what: str) -> None:
        super().__init__(f"Refused {what}.")
        self.what = what


class _NotJsonNumber(Exception):
    pass


class _OutOfRange(Exception):
    pass


class _TooLong(Exception):
    pass


def write_body(facts: Mapping[str, Any], contexts: Mapping[str, Any] | None = None) -> bytes:
    r"""The request body as UTF-8: the facts, then the contexts unless they are None.

    The facts and contexts may hold a mapping with str keys, a list, a tuple, a str, a bool,
    None, an int, a float, a Decimal, and subclasses of these. Apart from bool, a subclass of
    str, int, float, or Decimal is written as a value of that type. None is written as null at
    every level and keeps its key. A Decimal is written as str() in the C implementation of
    decimal writes it in a decimal context whose capitals is 1, regardless of the current
    decimal context. A string is escaped as JavaScript's JSON.stringify escapes it, so a
    surrogate code point goes out as a \uXXXX escape.

    These raise UnsendableValueError: NaN; an infinity; an int with more digits than
    sys.get_int_max_str_digits() allows, or a Decimal whose adjusted exponent has more, which
    only the pure-Python implementation of decimal can make; a Decimal that does not hold a
    well-formed number, which the pure-Python implementation can make, for example from a tuple
    that holds a bool as a digit; a mapping key that is not a str; a set, or any other iterable
    that is not a list, a tuple, a str, or a mapping; a value of any other type; a string that
    holds a high surrogate followed by a low one; a list or mapping that contains itself; a
    mapping that gives the same key twice; and a value that would nest the body deeper than LexQ
    allows. Facts or contexts that are not a mapping raise TypeError.
    """
    if not issubclass(type(facts), Mapping):
        raise TypeError("facts must be a mapping")
    if contexts is not None and not issubclass(type(contexts), Mapping):
        raise TypeError("contexts must be a mapping or None")
    writer = _Writer()
    writer.out.append('{"facts":')
    writer.top("facts", facts)
    if contexts is not None:
        writer.out.append(',"contexts":')
        writer.top("contexts", contexts)
    writer.out.append("}")
    return "".join(writer.out).encode("utf-8")


def read(body: bytes) -> Any:
    """The value a response body holds, made of dicts, lists, strs, Decimals, bools, and None.

    The body must be UTF-8. Every number becomes the Decimal its text gives, so 1.50 keeps its
    two decimal places. When an object repeats a key, the last value wins, as in JavaScript's
    JSON.parse. The current decimal context plays no part, and its flags stay as they were.

    Raises RefusedShapeError when the body nests more than MAX_RESPONSE_NESTING_DEPTH levels
    deep, holds a number longer than MAX_RESPONSE_NUMBER_LENGTH characters, or nests deeper
    than json.loads can read in the thread it runs in. json.loads builds no value past either
    limit: the depth is counted before it runs, and a number's length before Decimal() reads
    it. Raises UnreadableJsonError when the body is not UTF-8 or not JSON, holds NaN or an
    infinity, or holds a number whose exponent as a Decimal is below decimal.MIN_ETINY or whose
    adjusted exponent is above decimal.MAX_EMAX.
    """
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        refusal = UnreadableJsonError("The body is not UTF-8.")
    else:
        if _nests_too_deep(text):
            raise RefusedShapeError(f"a body nested deeper than {_contract.MAX_RESPONSE_NESTING_DEPTH} levels")
        number = _read_number if _PURE_DECIMAL else _read_decimal
        try:
            with decimal.localcontext(_READING):
                return json.loads(text, parse_float=number, parse_int=number, parse_constant=_refuse_constant)
        except json.JSONDecodeError as error:
            # The position alone: when json runs without its C accelerator, some of its messages
            # hold a character of the body.
            refusal = UnreadableJsonError(f"The body is not JSON at line {error.lineno}, column {error.colno}.")
        except ValueError:
            # Python's own scanner can raise a plain ValueError: on Python 3.11 it does for the
            # escape \u-123.
            refusal = UnreadableJsonError("The body is not JSON.")
        except _NotJsonNumber as error:
            refusal = UnreadableJsonError(f"The body holds {error}, which JSON does not have.")
        except _TooLong:
            refusal = RefusedShapeError(f"a number longer than {_contract.MAX_RESPONSE_NUMBER_LENGTH} characters")
        except (InvalidOperation, _OutOfRange):
            refusal = UnreadableJsonError("The body holds a number out of range.")
        except RecursionError:
            refusal = RefusedShapeError("a body that nests deeper than json.loads can read in this thread")
    # Raised outside the except clauses, so that the error has no __context__: the
    # UnicodeDecodeError and the JSONDecodeError each hold the whole body.
    raise refusal


def _nests_too_deep(text: str) -> bool:
    """Whether the body nests more than MAX_RESPONSE_NESTING_DEPTH levels deep, counting its
    outermost brackets as the first level."""
    # A body with no more opening brackets than the limit cannot nest deeper, and counting is
    # far quicker than following strings.
    if text.count("[") + text.count("{") <= _contract.MAX_RESPONSE_NESTING_DEPTH:
        return False
    depth = 0
    for match in _BRACKET_OR_STRING.finditer(text):
        if match.lastgroup == "open":
            depth += 1
            if depth > _contract.MAX_RESPONSE_NESTING_DEPTH:
                return True
        elif match.lastgroup == "close":
            depth -= 1
    return False


def _refuse_constant(name: str) -> Any:
    raise _NotJsonNumber(name)


def _read_decimal(text: str) -> Decimal:
    """The Decimal a JSON number gives, with the C implementation of decimal. json's scanner hands
    over the number as the body writes it, so its length counts the sign, the decimal point, and
    the exponent. Raises _TooLong for a number longer than MAX_RESPONSE_NUMBER_LENGTH, before
    Decimal() reads it."""
    if len(text) > _contract.MAX_RESPONSE_NUMBER_LENGTH:
        raise _TooLong
    return Decimal(text)


def _read_number(text: str) -> Decimal:
    """The Decimal that the C implementation's Decimal() makes of a JSON number, made with the
    pure-Python implementation. Raises _TooLong as _read_decimal does, and _OutOfRange where the
    C implementation raises InvalidOperation: for a number whose exponent as a Decimal is below
    decimal.MIN_ETINY or whose adjusted exponent is above decimal.MAX_EMAX."""
    if len(text) > _contract.MAX_RESPONSE_NUMBER_LENGTH:
        raise _TooLong
    if len(text) <= _IN_RANGE_LENGTH:
        return Decimal(text)
    match = _JSON_NUMBER.fullmatch(text)
    if match is None:
        raise ValueError("not a JSON number")
    sign, whole, fraction, written = match.groups(default="")
    magnitude = written.lstrip("+-").lstrip("0")
    if len(magnitude) > _MAX_EXPONENT_DIGITS:
        raise _OutOfRange
    exponent = (-1 if written.startswith("-") else 1) * int(magnitude or "0") - len(fraction)
    digits = (whole + fraction).lstrip("0") or "0"
    if exponent < decimal.MIN_ETINY or exponent + len(digits) - 1 > decimal.MAX_EMAX:
        raise _OutOfRange
    try:
        return Decimal(text)
    except ValueError:
        # Decimal() reads the digits and the exponent of a text with int(), which refuses more
        # than 4,300 digits by default, leading zeros included, so such a number is made from
        # its digits.
        return Decimal((1 if sign else 0, tuple(map(int, digits)), exponent))


def _decimal_text(sign: int, digits: tuple[int, ...], exponent: int) -> str:
    """The text that str() writes for a finite Decimal, in a decimal context whose capitals is
    1: 150000, 1.50, 0.0012, 1E-7, or 1.5E+5. Zeros before the first digit that is not zero are
    left out, as the C implementation leaves them out of every Decimal it makes."""
    coefficient = "".join(map(str, digits)).lstrip("0") or "0"
    adjusted = exponent + len(coefficient) - 1
    if exponent > 0 or adjusted < -6:
        fraction = "." + coefficient[1:] if len(coefficient) > 1 else ""
        text = f"{coefficient[0]}{fraction}E{adjusted:+d}"
    elif exponent == 0:
        text = coefficient
    elif adjusted >= 0:
        text = coefficient[: adjusted + 1] + "." + coefficient[adjusted + 1 :]
    else:
        text = "0." + "0" * (-adjusted - 1) + coefficient
    return "-" + text if sign else text


def _escape(match: "re.Match[str]") -> str:
    char = match.group()
    return _SHORT_ESCAPES.get(char) or f"\\u{ord(char):04x}"


class _Writer:
    def __init__(self) -> None:
        self.out: list[str] = []
        # Where the value being written is: facts or contexts, then each key or list index.
        self.path: list[str | int] = []
        # The ids of the lists and mappings that hold the value being written.
        self.ancestors: set[int] = set()

    def top(self, name: str, mapping: Mapping[str, Any]) -> None:
        self.path.append(name)
        self.container(mapping, _TOP_LEVEL)
        self.path.pop()

    def value(self, value: Any, level: int) -> None:
        """Writes a value. A list or mapping value sits at the given level of the body."""
        # The value's own type and not isinstance(), which trusts __class__, so a proxy that
        # reports another type is refused instead of reaching that type's methods.
        kind = type(value)
        if value is None:
            self.out.append("null")
        elif issubclass(kind, bool):
            self.out.append("true" if value else "false")
        elif issubclass(kind, str):
            self.string(value)
        elif issubclass(kind, int):
            self.out.append(self.integer(value))
        elif issubclass(kind, float):
            self.out.append(self.floating(value))
        elif issubclass(kind, Decimal):
            self.out.append(self.decimal(value))
        elif issubclass(kind, (Mapping, list, tuple)):
            self.container(value, level)
        elif issubclass(kind, (set, frozenset)):
            raise self.refused("is a set, whose order the client cannot rely on")
        elif issubclass(kind, Iterable):
            raise self.refused(
                self.typed(value, ", an iterable that is not a list or a tuple", "is an iterable that is not a list or a tuple")
            )
        else:
            raise self.refused(self.typed(value, ", which the client does not send", "has a type the client does not send"))

    def container(self, container: Any, level: int) -> None:
        if level > _contract.MAX_REQUEST_NESTING_DEPTH:
            raise self.refused(f"would nest the request body more than {_contract.MAX_REQUEST_NESTING_DEPTH} levels deep")
        if id(container) in self.ancestors:
            raise self.refused("contains itself, which JSON cannot carry")
        self.ancestors.add(id(container))
        if issubclass(type(container), Mapping):
            self.out.append("{")
            # A mapping can give the same key twice, and a JSON object should not hold a key twice.
            names: set[str] = set()
            for index, (key, item) in enumerate(container.items()):
                if not issubclass(type(key), str):
                    raise self.refused("has a key that is not a str, which JSON cannot carry")
                name = str.__str__(key)
                if name in names:
                    raise self.refused("has the same key twice, which a JSON object should not hold")
                names.add(name)
                if index:
                    self.out.append(",")
                self.path.append(key)
                self.string(key)
                self.out.append(":")
                self.value(item, level + 1)
                self.path.pop()
            self.out.append("}")
        else:
            self.out.append("[")
            for index, item in enumerate(container):
                if index:
                    self.out.append(",")
                self.path.append(index)
                self.value(item, level + 1)
                self.path.pop()
            self.out.append("]")
        self.ancestors.discard(id(container))

    def string(self, text: str) -> None:
        # str.__str__ gives a plain str, so a subclass cannot change what is written.
        plain = str.__str__(text)
        if _SURROGATE_PAIR.search(plain):
            raise self.refused("holds a high surrogate followed by a low one, which LexQ reads as one character")
        self.out.append('"' + _NEEDS_ESCAPE.sub(_escape, plain) + '"')

    def integer(self, value: int) -> str:
        # int.__repr__ and not repr(), so a subclass such as an IntEnum is written as its number.
        try:
            return int.__repr__(value)
        except ValueError:
            raise self.refused("is an int with more digits than sys.get_int_max_str_digits() allows") from None

    def floating(self, value: float) -> str:
        if math.isnan(value):
            raise self.refused("is NaN, which JSON cannot carry")
        if math.isinf(value):
            raise self.refused(f"is {'Infinity' if math.copysign(1.0, value) > 0 else '-Infinity'}, which JSON cannot carry")
        return float.__repr__(value)

    def decimal(self, value: Decimal) -> str:
        # Decimal's own methods, and with the C implementation a context's to_sci_string, so a
        # subclass that overrides a public method, such as __str__ or is_nan(), can neither hide a
        # NaN or an infinity nor change the text written.
        if Decimal.is_nan(value):
            raise self.refused("is NaN, which JSON cannot carry")
        if Decimal.is_infinite(value):
            raise self.refused(f"is {'-Infinity' if Decimal.is_signed(value) else 'Infinity'}, which JSON cannot carry")
        if not _PURE_DECIMAL:
            return _WRITING.to_sci_string(value)
        # The pure-Python to_sci_string() calls a subclass's __str__, so the text is made here
        # from the parts that as_tuple() gives. In the pure-Python implementation, int subclasses
        # can put other objects in those parts, for example: a tuple's sign and exponent are kept
        # as given, arithmetic keeps what the subclasses' operators return, and each digit of a
        # tuple is stored as str() writes it. int.__index__ reads an int sign or exponent as a
        # plain int and raises TypeError for anything else, as_tuple() raises whatever int()
        # raises for a digit it cannot read, and digits are written without leading zeros. A
        # Decimal with a sign other than 0 or 1, no digits, a digit outside 0 to 9, or a part that
        # raises an Exception there is refused outside the except clause, so that the error has
        # no __context__ whose message would quote its characters.
        try:
            parts = Decimal.as_tuple(value)
            sign, digits, exponent = int.__index__(parts.sign), parts.digits, int.__index__(cast(int, parts.exponent))
        except Exception:
            sign, digits, exponent = 0, (), 0
        if sign not in (0, 1) or not digits or not all(0 <= digit <= 9 for digit in digits):
            raise self.refused("is a Decimal that does not hold a well-formed number")
        try:
            return _decimal_text(sign, digits, exponent)
        except ValueError:
            problem = "is a Decimal whose adjusted exponent has more digits than sys.get_int_max_str_digits() allows"
            raise self.refused(problem) from None

    def refused(self, problem: str) -> UnsendableValueError:
        """The refusal of the value at the current path, with the path made one line and cut."""
        steps: list[str] = []
        for step in self.path:
            if type(step) is int:
                steps.append(f"[{step}]")
            else:
                name = str.__str__(step)
                steps.append(f".{name}" if steps else name)
        where = "".join(steps)
        limit = _contract.MAX_KEY_PATH_LENGTH
        # Escaping only lengthens text, so escaping the part that can be shown and then cutting
        # it gives what escaping the whole path and then cutting it would give.
        return UnsendableValueError(f"{_text.cut(_text.escaped(where[: limit + 1]), limit)} {problem}")

    @staticmethod
    def typed(value: Any, after_name: str, unnamed: str) -> str:
        """The text "has type <name><after_name>", or unnamed when the type has no ordinary name,
        such as a class that type() made with a name that holds a line break."""
        kind = type(value)
        module, name = getattr(kind, "__module__", None), getattr(kind, "__qualname__", None)
        if type(module) is str and type(name) is str:
            full = name if module == "builtins" else f"{module}.{name}"
            if _PLAIN_TYPE_NAME.fullmatch(full):
                return f"has type {full}{after_name}"
        return unnamed
