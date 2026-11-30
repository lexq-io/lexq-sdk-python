r"""Writes the request body and reads response bodies as JSON.

The json module cannot write a Decimal as a JSON number, and it writes NaN and the
infinities, which JSON does not have, so the request body is written here. A response is read
with json.loads, with every number read as a Decimal so that it keeps its digits and exponent.
"""

import decimal
import json
import math
import re
from collections.abc import Iterable, Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from lexq import _contract, _text

# The level of the facts and the contexts: inside the body's outermost braces.
_TOP_LEVEL = 2

# A Decimal is written, and every number is read, with these decimal contexts and never with
# the caller's current one, in which capitals set to 0 would write 1E-7 as 1e-7, and an
# untrapped InvalidOperation would turn a number whose exponent a Decimal cannot hold into NaN.
_WRITING = decimal.Context(capitals=1)
_READING = decimal.Context(traps=[InvalidOperation])

# The name of an ordinary class, such as datetime.datetime.
_PLAIN_TYPE_NAME = re.compile(r"[A-Za-z0-9_.<>]{1,200}")

# What a JSON string cannot hold as it is, and the surrogate code points, which UTF-8 cannot
# carry. JavaScript's JSON.stringify escapes the same characters.
_NEEDS_ESCAPE = re.compile('[\x00-\x1f"\\\\\U0000d800-\U0000dfff]')
_SHORT_ESCAPES = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}

# A high surrogate followed by a low one. When the two are sent as escapes, LexQ reads them as
# one character, so the string would not come back as it was sent.
_SURROGATE_PAIR = re.compile("[\U0000d800-\U0000dbff][\U0000dc00-\U0000dfff]")

# The deepest response read, counting the body's outermost brackets: far more than the 32
# levels LexQ takes in a request. json.loads reads nesting by recursion: on macOS, in a thread
# with a 64 KiB stack, Python 3.11 and 3.13 crashed on a body nested 1,000 levels deep instead
# of raising RecursionError.
_MAX_READ_NESTING_DEPTH = 256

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


class _NotJsonNumber(Exception):
    pass


def write_body(facts: Mapping[str, Any], contexts: Mapping[str, Any] | None = None) -> bytes:
    r"""The request body as UTF-8: the facts, then the contexts unless they are None.

    The facts and contexts may hold a mapping with str keys, a list, a tuple, a str, a bool,
    None, an int, a float, a Decimal, and subclasses of these. Apart from bool, a subclass of
    str, int, float, or Decimal is written as a value of that type. None is written as null at
    every level and keeps its key. A Decimal is written as str() writes it in a decimal context
    whose capitals is 1, regardless of the current decimal context. A string is escaped as
    JavaScript's JSON.stringify escapes it, so a surrogate code point goes out as a \uXXXX
    escape.

    These raise UnsendableValueError: NaN; an infinity; an int with more digits than
    sys.get_int_max_str_digits() allows; a mapping key that is not a str; a set, or any other
    iterable that is not a list, a tuple, a str, or a mapping; a value of any other type; a
    string that holds a high surrogate followed by a low one; a list or mapping that contains
    itself; a mapping that gives the same key twice; and a value that would nest the body deeper
    than LexQ allows. Facts or contexts that are not a mapping raise TypeError.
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

    Raises UnreadableJsonError when the body is not UTF-8 or not JSON, holds NaN or an
    infinity, holds a number whose exponent a Decimal cannot hold, nests more than 256 levels
    deep, or nests deeper than json.loads can read in the thread it runs in.
    """
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        problem = "The body is not UTF-8."
    else:
        if _nests_too_deep(text):
            raise UnreadableJsonError(f"The body nests more than {_MAX_READ_NESTING_DEPTH} levels deep.")
        try:
            with decimal.localcontext(_READING):
                return json.loads(text, parse_float=Decimal, parse_int=Decimal, parse_constant=_refuse_constant)
        except json.JSONDecodeError as error:
            # The position alone: when json runs without its C accelerator, some of its messages
            # hold a character of the body.
            problem = f"The body is not JSON at line {error.lineno}, column {error.colno}."
        except ValueError:
            # Python's own scanner can raise a plain ValueError: on Python 3.11 it does for the
            # escape \u-123.
            problem = "The body is not JSON."
        except _NotJsonNumber as error:
            problem = f"The body holds {error}, which JSON does not have."
        except InvalidOperation:
            problem = "The body holds a number whose exponent a Decimal cannot hold."
        except RecursionError:
            problem = "The body nests deeper than json.loads can read in this thread."
    # Raised outside the except clauses, so that the error has no __context__: the
    # UnicodeDecodeError and the JSONDecodeError each hold the whole body.
    raise UnreadableJsonError(problem)


def _nests_too_deep(text: str) -> bool:
    # A body with no more opening brackets than the limit cannot nest deeper, and counting is
    # far quicker than following strings.
    if text.count("[") + text.count("{") <= _MAX_READ_NESTING_DEPTH:
        return False
    depth = 0
    for match in _BRACKET_OR_STRING.finditer(text):
        if match.lastgroup == "open":
            depth += 1
            if depth > _MAX_READ_NESTING_DEPTH:
                return True
        elif match.lastgroup == "close":
            depth -= 1
    return False


def _refuse_constant(name: str) -> Any:
    raise _NotJsonNumber(name)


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
        # Decimal's own methods and a context's to_sci_string, so a subclass can neither hide a NaN
        # or an infinity nor change the text written.
        if Decimal.is_nan(value):
            raise self.refused("is NaN, which JSON cannot carry")
        if Decimal.is_infinite(value):
            raise self.refused(f"is {'-Infinity' if Decimal.is_signed(value) else 'Infinity'}, which JSON cannot carry")
        return _WRITING.to_sci_string(value)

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
