"""How lexq._json.read reads a response body, and the bodies it refuses."""

import _pydecimal
import decimal
import json
import subprocess
import sys
import tracemalloc
import unittest
from decimal import Decimal
from typing import Any
from unittest import mock

from lexq import _contract, _json


# The message for a body that is not JSON: the position and nothing from the body.
NOT_JSON = r"^The body is not JSON at line \d+, column \d+\.$"

# The deepest body read, and the message for one nested deeper.
DEEPEST = _contract.MAX_RESPONSE_NESTING_DEPTH
TOO_DEEP = f"Refused a body nested deeper than {DEEPEST} levels."

# The longest number read, and the message for a longer one.
LONGEST = _contract.MAX_RESPONSE_NUMBER_LENGTH
TOO_LONG = f"Refused a number longer than {LONGEST} characters."

# The message for a number that the C implementation of decimal cannot hold.
OUT_OF_RANGE = "The body holds a number out of range."


def read(text: str) -> Any:
    return _json.read(text.encode("utf-8"))


class ReadTest(unittest.TestCase):
    def refusal(self, body: bytes) -> str:
        with self.assertRaises(_json.UnreadableJsonError) as caught:
            _json.read(body)
        self.assertIsNone(caught.exception.__cause__)
        self.assertIsNone(caught.exception.__context__)
        return str(caught.exception)

    def test_reads_every_number_as_a_decimal_with_its_digits_and_exponent(self) -> None:
        for text in (
            "1.50",
            "0.0000001",
            "1e-07",
            "150000",
            "150000.0",
            "1E+400",
            "-0",
            "-0.0",
            "1234567890123456789012345678901234.567890",
        ):
            with self.subTest(text=text):
                value = read(text)
                self.assertIs(type(value), Decimal)
                self.assertEqual(value.as_tuple(), Decimal(text).as_tuple())

    def test_reads_numbers_longer_than_int_reads_by_default(self) -> None:
        # The pure-Python Decimal() reads the digits of a text with int(), which refuses more than
        # 4,300 of them by default, leading zeros included.
        cases = [
            ("9" * 5000, (0, (9,) * 5000, 0)),
            ("-0." + "0" * 5000 + "1", (1, (1,), -5001)),
            ("0." + "0" * 5000, (0, (0,), -5000)),
            ("1e" + "0" * 5000 + "1", (0, (1,), 1)),
        ]
        previous = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(4300)
            for text, parts in cases:
                with self.subTest(text=text[:20]):
                    self.assertEqual(read(text).as_tuple(), parts)
        finally:
            sys.set_int_max_str_digits(previous)

    def test_reads_objects_lists_strings_bools_and_null(self) -> None:
        value = read('{"a":[true,false,null,"s",{}],"b":{}}')
        self.assertEqual(value, {"a": [True, False, None, "s", {}], "b": {}})
        self.assertIs(type(value), dict)
        self.assertIs(type(value["a"]), list)

    def test_reads_escapes_and_characters_outside_ascii(self) -> None:
        self.assertEqual(read('"q\\"b\\\\s\\/\\b\\f\\n\\r\\t\\u0041"'), 'q"b\\s/\b\f\n\r\tA')
        self.assertEqual(read('"\\ud83d\\uDE00"'), "\N{GRINNING FACE}")
        self.assertEqual(read('"\N{GRINNING FACE} €"'), "\N{GRINNING FACE} €")
        # An escaped surrogate on its own is valid JSON, and the string keeps it.
        self.assertEqual(read('"a\\uD800b"'), "a\U0000d800b")
        self.assertEqual(read('"\x7f"'), "\x7f")

    def test_reads_an_unpaired_surrogate_back_inside_lists_and_objects(self) -> None:
        # LexQ writes the escape in upper case.
        value = read('{"a":["x\\uDC00",{"b":"\\uD800y"}],"c":{"d":"\\uDFFF"}}')
        self.assertEqual(value, {"a": ["x\U0000dc00", {"b": "\U0000d800y"}], "c": {"d": "\U0000dfff"}})

    def test_keeps_the_last_value_of_a_repeated_key(self) -> None:
        value = read('{"a":1,"b":2,"a":3}')
        self.assertEqual(list(value), ["a", "b"])
        self.assertEqual(value["a"], Decimal(3))

    def test_reads_keys_that_name_attributes_as_ordinary_keys(self) -> None:
        value = read('{"__class__":"x","__dict__":{"y":1},"__proto__":[],"@class":"x"}')
        self.assertIs(type(value), dict)
        self.assertEqual(list(value), ["__class__", "__dict__", "__proto__", "@class"])

    def test_reads_back_what_write_body_wrote(self) -> None:
        amount = Decimal("1234567890123456789012345678901234.567890")
        facts = {"amount": amount, "rate": 0.1, "count": 3, "text": "é€\N{GRINNING FACE}\U0000d800", "list": [True, None]}
        value = _json.read(_json.write_body(facts, {"trafficKey": "k-1"}))
        self.assertEqual(value["facts"]["amount"].as_tuple(), amount.as_tuple())
        self.assertEqual(value["facts"]["rate"], Decimal("0.1"))
        self.assertEqual(value["facts"]["count"], Decimal(3))
        self.assertEqual(value["facts"]["text"], "é€\N{GRINNING FACE}\U0000d800")
        self.assertEqual(value["facts"]["list"], [True, None])
        self.assertEqual(value["contexts"], {"trafficKey": "k-1"})

    def test_refuses_text_that_is_not_json(self) -> None:
        # A \u escape with digits that are not ASCII.
        three = "\N{ARABIC-INDIC DIGIT THREE}"
        texts = [
            "", " ", "{", "[", "[1,]", '{"a":1,}', '{"a" 1}', '{"a":}', "{a:1}", "[1 2]", "{} {}",
            "01", "1.", ".5", "+1", "1e", "1e+", "-", "- 1", "'a'", "tru", "nul", "True",
            '"unterminated', '"\\x"', '"\\u12G4"', '"\\u123"', '"\\u' + three * 4 + '"',
            '"a\x01"', '"a\nb"', "\N{ZERO WIDTH NO-BREAK SPACE}{}", '{"a":1}x', "[1]]",
        ]  # fmt: skip
        for text in texts:
            with self.subTest(text=text):
                self.assertRegex(self.refusal(text.encode("utf-8")), NOT_JSON)

    def test_refuses_nan_and_the_infinities(self) -> None:
        for text, name in (("NaN", "NaN"), ("[Infinity]", "Infinity"), ('{"a":-Infinity}', "-Infinity")):
            with self.subTest(text=text):
                self.assertEqual(self.refusal(text.encode("utf-8")), f"The body holds {name}, which JSON does not have.")

    def test_refuses_a_body_that_is_not_utf8(self) -> None:
        # Invalid bytes, a surrogate encoded on its own as CESU-8 writes it, an overlong "/",
        # and a byte that UTF-8 never uses.
        for body in (b"\xc3\x28", b'"\xed\xa0\x80"', b'"\xc0\xaf"', b'"\xff"'):
            with self.subTest(body=body):
                self.assertEqual(self.refusal(body), "The body is not UTF-8.")

    def test_reads_the_numbers_the_c_decimal_holds_and_refuses_the_rest(self) -> None:
        emax, etiny = decimal.MAX_EMAX, decimal.MIN_ETINY
        held = [
            (f"1e{emax}", (0, (1,), emax)),
            (f"9.99e{emax}", (0, (9, 9, 9), emax - 2)),
            (f"0e{emax}", (0, (0,), emax)),
            # Zeros before the first digit that is not zero do not count.
            (f"0.01e{emax + 1}", (0, (1,), emax - 1)),
            (f"0.00e{emax + 2}", (0, (0,), emax)),
            (f"1e{etiny}", (0, (1,), etiny)),
            (f"-0e{etiny}", (1, (0,), etiny)),
        ]
        for text, parts in held:
            with self.subTest(text=text):
                self.assertEqual(read(text).as_tuple(), parts)
        out_of_range = [
            f"1e{emax + 1}",
            "1e1000000000000000000",
            f"10e{emax}",
            f"0e{emax + 1}",
            f"1e{etiny - 1}",
            f"1.0e{etiny}",
            f"0e{etiny - 1}",
            # Exponents written with more digits than int() reads by default.
            "1e" + "9" * 5000,
            "0e-" + "9" * 5000,
        ]
        for text in out_of_range:
            with self.subTest(text=text[:40]):
                self.assertEqual(self.refusal(text.encode("utf-8")), OUT_OF_RANGE)

    def test_knows_which_implementation_of_decimal_it_has(self) -> None:
        self.assertIs(_json._PURE_DECIMAL, decimal.Decimal is _pydecimal.Decimal)

    def test_reads_numbers_the_same_whatever_the_current_context(self) -> None:
        with decimal.localcontext() as context:
            # localcontext() copies the flags that earlier code left in this thread's context.
            context.clear_flags()
            context.traps[decimal.InvalidOperation] = False
            self.assertEqual(self.refusal(b"1e1000000000000000000"), OUT_OF_RANGE)
            self.assertFalse(context.flags[decimal.InvalidOperation])

    def test_reads_64_levels_and_refuses_one_more_before_parsing(self) -> None:
        self.assertEqual(DEEPEST, 64)
        for opening, closing in (("[", "]"), ('{"a":', "}")):
            with self.subTest(opening=opening):
                deepest = opening * DEEPEST + "null" + closing * DEEPEST
                self.assertEqual(json.dumps(read(deepest), separators=(",", ":")), deepest)
                too_deep = opening * (DEEPEST + 1) + "null" + closing * (DEEPEST + 1)
                self.assertEqual(self.refusal(too_deep.encode("utf-8")), TOO_DEEP)
                with mock.patch("json.loads") as loads, self.assertRaises(_json.RefusedShapeError):
                    _json.read(too_deep.encode("utf-8"))
                loads.assert_not_called()
        # 64 levels with more than 64 opening brackets, so read follows every bracket.
        wide = "[" * DEEPEST + "null" + "]" * (DEEPEST - 1) + ",[]]"
        self.assertEqual(json.dumps(read(wide), separators=(",", ":")), wide)
        # Brackets in a string do not count, even after an escaped quote, and a string with no
        # closing quote does not make the rest of the body count.
        brackets = "[" * (DEEPEST + 1)
        self.assertEqual(read('["' + brackets + '"]'), [brackets])
        self.assertEqual(read('["\\"' + brackets + '"]'), ['"' + brackets])
        self.assertRegex(self.refusal(('["' + brackets).encode("utf-8")), NOT_JSON)

    def test_reads_a_number_as_long_as_the_limit_and_refuses_a_longer_one_before_decimal_reads_it(self) -> None:
        self.assertEqual(LONGEST, 10_000)
        # The length counts the sign, the decimal point, and the exponent. Each shape gives a
        # number n characters long and the parts of its Decimal, written out because the
        # pure-Python Decimal() refuses more than 4,300 digits by default.
        shapes = {
            "digits": lambda n: ("9" * n, (0, (9,) * n, 0)),
            "sign": lambda n: ("-" + "9" * (n - 1), (1, (9,) * (n - 1), 0)),
            "point": lambda n: ("-1." + "5" * (n - 3), (1, (1,) + (5,) * (n - 3), 3 - n)),
            "exponent": lambda n: ("-1." + "5" * (n - 7) + "e+10", (1, (1,) + (5,) * (n - 7), 17 - n)),
        }
        for name, shape in shapes.items():
            with self.subTest(name):
                longest, parts = shape(LONGEST)
                self.assertEqual(len(longest), LONGEST)
                self.assertEqual(read('{"a":[' + longest + "]}")["a"][0].as_tuple(), parts)
                too_long, _ = shape(LONGEST + 1)
                self.assertEqual(self.refusal(('{"a":[' + too_long + "]}").encode("utf-8")), TOO_LONG)
        made: list[str] = []
        with mock.patch.object(_json, "Decimal", side_effect=lambda text: made.append(text) or Decimal(text)):
            with self.assertRaises(_json.RefusedShapeError):
                read("[1," + "9" * (LONGEST + 1) + "]")
        self.assertNotIn("9" * (LONGEST + 1), made)

    def test_counting_the_depth_holds_no_memory_for_each_escape(self) -> None:
        # More opening brackets than the limit make read follow every string to count the depth.
        body = '["' + "\\n" * 500_000 + '",' + ",".join(["[]"] * (DEEPEST + 1)) + "]"
        tracemalloc.start()
        try:
            value = read(body)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(len(value), DEEPEST + 2)
        self.assertLess(peak, 16 * 2**20)

    def test_a_deep_body_does_not_crash_the_process(self) -> None:
        # json.loads reads nesting by recursion. On macOS, Python 3.13 crashed on a body nested
        # 8,000 levels deep in a thread with a 1 MiB stack instead of raising RecursionError, and
        # Python 3.11 crashed on one nested 500,000 levels deep in the main thread after
        # sys.setrecursionlimit(1000000). So this runs in a child process.
        code = "\n".join(
            [
                "import sys, threading",
                "from lexq import _json",
                "def run():",
                "    try:",
                "        _json.read(b'[' * 500_000 + b']' * 500_000)",
                "    except _json.UnreadableJsonError as error:",
                "        print(error)",
                "threading.stack_size(1 << 20)",
                "thread = threading.Thread(target=run)",
                "thread.start()",
                "thread.join()",
                "sys.setrecursionlimit(1_000_000)",
                "run()",
            ]
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
        self.assertEqual((result.returncode, result.stdout), (0, TOO_DEEP + "\n" + TOO_DEEP + "\n"))

    def test_refuses_a_body_json_loads_cannot_read_in_this_thread(self) -> None:
        # Python's own scanner reads nesting by Python recursion, so a low recursion limit stands
        # in for a thread already deep in calls.
        depth, frame = 0, sys._getframe()
        while frame is not None:
            depth, frame = depth + 1, frame.f_back
        previous = sys.getrecursionlimit()
        with (
            mock.patch("json.decoder.scanstring", json.decoder.py_scanstring),
            mock.patch("json.scanner.make_scanner", json.scanner.py_make_scanner),
        ):
            sys.setrecursionlimit(depth + 100)
            try:
                message = self.refusal(("[" * DEEPEST + "]" * DEEPEST).encode("utf-8"))
            finally:
                sys.setrecursionlimit(previous)
        self.assertEqual(message, "Refused a body that nests deeper than json.loads can read in this thread.")

    def test_never_quotes_the_body(self) -> None:
        message = self.refusal(b'{"secret": tru}')
        self.assertNotIn("secret", message)
        self.assertNotIn("tru", message)

    def test_never_quotes_the_body_when_json_runs_without_its_c_accelerator(self) -> None:
        # Python's own scanner writes the character of an invalid escape or control character
        # into its message.
        with (
            mock.patch("json.decoder.scanstring", json.decoder.py_scanstring),
            mock.patch("json.scanner.make_scanner", json.scanner.py_make_scanner),
        ):
            for body in (b'"\\x"', b'"a\x01"'):
                with self.subTest(body=body):
                    self.assertRegex(self.refusal(body), NOT_JSON)
            # On Python 3.11 this escape makes the scanner raise a plain ValueError.
            self.assertRegex(self.refusal(b'"\\u-123"'), r"^The body is not JSON( at line \d+, column \d+)?\.$")


if __name__ == "__main__":
    unittest.main()
