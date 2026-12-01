"""lexq._text makes text the client did not write fit for one line of a log."""

import unittest

from lexq import _text


class EscapedTest(unittest.TestCase):
    def test_leaves_printable_text_as_it_is(self) -> None:
        for text in ("facts.items[3]", "é € \N{GRINNING FACE}", "a\N{NO-BREAK SPACE}b", ""):
            with self.subTest(text=text):
                self.assertEqual(_text.escaped(text), text)

    def test_escapes_each_utf16_code_unit_of_what_would_break_or_change_the_line(self) -> None:
        cases = {
            # Control characters (Cc).
            "\n": "\\u000a",
            "\t": "\\u0009",
            "\x00": "\\u0000",
            "\x7f": "\\u007f",
            "\x85": "\\u0085",
            # Format characters (Cf): a right-to-left override, a zero width space, a soft hyphen,
            # a byte order mark, and a tag letter, which takes two UTF-16 code units.
            "\N{RIGHT-TO-LEFT OVERRIDE}": "\\u202e",
            "\N{ZERO WIDTH SPACE}": "\\u200b",
            "\N{SOFT HYPHEN}": "\\u00ad",
            "\N{ZERO WIDTH NO-BREAK SPACE}": "\\ufeff",
            "\U000e0041": "\\udb40\\udc41",
            # Unassigned code points (Cn): a noncharacter, and one that Python 3.11 does not assign
            # but Python 3.13 makes a format character.
            "\U0000fdd0": "\\ufdd0",
            "\U00013439": "\\ud80d\\udc39",
            # Line and paragraph separators (Zl, Zp), and surrogate code points (Cs).
            "\N{LINE SEPARATOR}": "\\u2028",
            "\N{PARAGRAPH SEPARATOR}": "\\u2029",
            "\U0000d800": "\\ud800",
            "\U0000dfff": "\\udfff",
        }
        for char, escape in cases.items():
            with self.subTest(code=f"U+{ord(char):04X}"):
                self.assertEqual(_text.escaped(f"a{char}b"), f"a{escape}b")


class CutTest(unittest.TestCase):
    def test_keeps_text_that_fits(self) -> None:
        self.assertEqual(_text.cut("abc", 3), "abc")
        self.assertEqual(_text.cut("a\N{GRINNING FACE}", 3), "a\N{GRINNING FACE}")
        self.assertEqual(_text.cut("", 3), "")

    def test_cuts_to_the_limit_and_does_not_count_the_dots(self) -> None:
        self.assertEqual(_text.cut("abcd", 3), "abc...")

    def test_never_splits_a_character_that_takes_two_code_units(self) -> None:
        self.assertEqual(_text.cut("ab\N{GRINNING FACE}", 3), "ab...")
        self.assertEqual(_text.cut("\N{GRINNING FACE}\N{GRINNING FACE}", 3), "\N{GRINNING FACE}...")


if __name__ == "__main__":
    unittest.main()
