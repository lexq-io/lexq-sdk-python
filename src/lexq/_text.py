r"""Text the client did not write, made fit for one line of a log.

A line break, such as a line feed or a line separator, would start a new line. Another
control character, or a format character such as a right-to-left override (U+202E), would
change how the line reads, and UTF-8 cannot carry a surrogate code point. A code point that
the running Python's Unicode database does not assign can be a format character in a later
Unicode version: U+13439 is unassigned in Python 3.11 and a format character in Python 3.13.
"""

import unicodedata

# The Unicode general categories that are escaped: control (Cc), format (Cf), unassigned (Cn),
# surrogate (Cs), line separator (Zl), and paragraph separator (Zp).
_UNPRINTABLE = frozenset({"Cc", "Cf", "Cn", "Cs", "Zl", "Zp"})


def escaped(text: str) -> str:
    r"""The text with each control character, format character, unassigned code point,
    surrogate code point, and line or paragraph separator written as a \uXXXX escape, one for
    each UTF-16 code unit."""
    return "".join(_escape(char) if unicodedata.category(char) in _UNPRINTABLE else char for char in text)


def one_line(text: str, max_units: int) -> str:
    """The text with each run of control characters, format characters, unassigned code
    points, surrogate code points, and line and paragraph separators made one space, the
    space separators at either end removed, and the rest cut as cut() cuts it.

    It stops reading once it knows the text runs past max_units."""
    out: list[str] = []
    units = 0
    # Spaces wait here until a character follows them, so none is left at either end.
    pending: list[str] = []
    in_run = False
    for char in text:
        category = unicodedata.category(char)
        # More spaces than the limit holds would be cut anyway, so no more are kept.
        if category in _UNPRINTABLE:
            if not in_run and len(pending) <= max_units:
                pending.append(" ")
            in_run = True
            continue
        in_run = False
        if category == "Zs":
            if len(pending) <= max_units:
                pending.append(char)
            continue
        if out:
            waiting = pending
        else:
            waiting = []
        pending = []
        for item in (*waiting, char):
            units += 2 if ord(item) > 0xFFFF else 1
            if units > max_units:
                return "".join(out) + "..."
            out.append(item)
    return "".join(out)


def cut(text: str, max_units: int) -> str:
    """The text cut to at most max_units UTF-16 code units, with ... where it was cut. A
    character outside the Basic Multilingual Plane takes two code units, and a cut never
    splits one. The ... is not counted."""
    units = 0
    for index, char in enumerate(text):
        units += 2 if ord(char) > 0xFFFF else 1
        if units > max_units:
            return text[:index] + "..."
    return text


def _escape(char: str) -> str:
    code = ord(char)
    if code > 0xFFFF:
        code -= 0x10000
        return f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}"
    return f"\\u{code:04x}"
