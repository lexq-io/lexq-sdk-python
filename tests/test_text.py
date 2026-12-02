"""lexq._text makes text the client did not write fit for one line of a log."""

import tracemalloc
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


class OneLineTest(unittest.TestCase):
    def test_makes_each_run_of_what_would_break_the_line_one_space_and_trims_the_ends(self) -> None:
        self.assertEqual(_text.one_line(" a\r\n\N{LINE SEPARATOR}b\N{RIGHT-TO-LEFT OVERRIDE} c\x00 ", 100), "a b  c")
        self.assertEqual(_text.one_line("\x00\N{NO-BREAK SPACE}", 100), "")

    def test_cuts_as_cut_does(self) -> None:
        self.assertEqual(_text.one_line("abcd", 3), "abc...")
        self.assertEqual(_text.one_line("ab\N{GRINNING FACE}", 3), "ab...")
        self.assertEqual(_text.one_line("abc   ", 3), "abc")

    def test_keeps_no_more_spaces_than_the_limit_holds(self) -> None:
        # A long run of spaces inside the text is cut where the limit falls, and the run beyond
        # it is not kept while the rest of the text is read.
        spaces = "a" + " " * 1_000_000 + "b"
        tracemalloc.start()
        try:
            self.assertEqual(_text.one_line(spaces, 10), "a" + " " * 9 + "...")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 100_000)
        self.assertEqual(_text.one_line("a" + "\x00 " * 500_000 + "b", 10), "a" + " " * 9 + "...")


if __name__ == "__main__":
    unittest.main()
