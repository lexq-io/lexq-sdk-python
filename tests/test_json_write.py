"""The request body lexq._json.write_body writes, and the values it refuses."""

import _pydecimal
import decimal
import json
import sys
import unittest
from collections import OrderedDict, namedtuple
from collections.abc import Iterator, Mapping
from datetime import datetime
from decimal import Decimal
from enum import Enum, IntEnum, StrEnum
from fractions import Fraction
from types import MappingProxyType
from typing import Any

from lexq import _json
from lexq._contract import MAX_KEY_PATH_LENGTH, MAX_REQUEST_NESTING_DEPTH

# A high surrogate followed by a low one: two code points in a Python str, one character in
# UTF-16.
SURROGATE_PAIR = "\U0000d83d\U0000de00"


def body(facts: Any, contexts: Any = None) -> str:
    return _json.write_body(facts, contexts).decode("utf-8")


def nested_lists(levels: int) -> list[Any]:
    """Lists, each holding the next, that take the given number of levels."""
    value: list[Any] = []
    for _ in range(levels - 1):
        value = [value]
    return value


def nested_mappings(levels: int) -> dict[str, Any]:
    """Mappings, each holding the next, that take the given number of levels."""
    value: dict[str, Any] = {}
    for _ in range(levels - 1):
        value = {"m": value}
    return value


def levels(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max(map(levels, value.values()), default=0)
    if isinstance(value, list):
        return 1 + max(map(levels, value), default=0)
    return 0


class WriteBodyTest(unittest.TestCase):
    def refusal(self, facts: Any, contexts: Any = None) -> str:
        with self.assertRaises(_json.UnsendableValueError) as caught:
            _json.write_body(facts, contexts)
        return str(caught.exception)

    def test_writes_the_facts_and_leaves_out_contexts_that_are_none(self) -> None:
        self.assertEqual(body({"a": 1}), '{"facts":{"a":1}}')
        self.assertEqual(body({"a": 1}, {"trafficKey": "k"}), '{"facts":{"a":1},"contexts":{"trafficKey":"k"}}')
        self.assertEqual(body({}, {}), '{"facts":{},"contexts":{}}')

    def test_keeps_the_key_order_and_writes_none_as_null_with_its_key(self) -> None:
        self.assertEqual(body({"b": None, "a": [None, {"c": None}]}), '{"facts":{"b":null,"a":[null,{"c":null}]}}')

    def test_writes_bools_as_true_and_false(self) -> None:
        self.assertEqual(body({"t": True, "f": False}), '{"facts":{"t":true,"f":false}}')

    def test_writes_numbers_as_contract_md_says(self) -> None:
        cases = [
            (0.1, "0.1"),
            (150000.0, "150000.0"),
            (0.0000001, "1e-07"),
            (1e21, "1e+21"),
            (-0.0, "-0.0"),
            (150000, "150000"),
            (-7, "-7"),
            (Decimal("1.50"), "1.50"),
            (Decimal("0.0000001"), "1E-7"),
            (Decimal("1E+400"), "1E+400"),
            (Decimal("-0.00"), "-0.00"),
            (Decimal("1234567890123456789012345678901234.567890"), "1234567890123456789012345678901234.567890"),
        ]
        for value, text in cases:
            with self.subTest(value=value):
                self.assertEqual(body({"n": value}), '{"facts":{"n":' + text + "}}")

    def test_writes_a_decimal_the_same_whatever_the_current_context(self) -> None:
        with decimal.localcontext() as context:
            context.capitals = 0
            self.assertEqual(body({"n": Decimal("0.0000001"), "m": Decimal("1E+400")}), '{"facts":{"n":1E-7,"m":1E+400}}')

    def test_writes_a_decimal_as_str_writes_it(self) -> None:
        # Every place the point and the exponent can take, against str() in a decimal context
        # whose capitals is 1. The text the client makes with the pure-Python decimal is checked
        # here too, so that it is checked against the C implementation where there is one.
        context = decimal.Context(capitals=1)
        for sign in (0, 1):
            for digits in ((0,), (5,), (1, 2), (1, 0, 0), (1, 2, 3, 4, 5, 6, 7, 8, 9)):
                for exponent in [*range(-12, 8), decimal.MAX_EMAX - len(digits) + 1, decimal.MIN_ETINY]:
                    value = Decimal((sign, digits, exponent))
                    text = context.to_sci_string(value)
                    with self.subTest(value=value):
                        self.assertEqual(_json._decimal_text(sign, digits, exponent), text)
                        self.assertEqual(body({"n": value}), '{"facts":{"n":' + text + "}}")

    def test_writes_a_decimal_that_only_the_pure_python_decimal_makes(self) -> None:
        # The C implementation refuses to make either Decimal. The client sends the first for
        # LexQ to answer, and cannot write the adjusted exponent of the second.
        larger, longer = (0, (1,), decimal.MAX_EMAX + 1), (0, (1,), 10**5000)
        if decimal.Decimal is not _pydecimal.Decimal:
            for name, parts in (("larger", larger), ("longer", longer)):
                # In a context of its own, so the flag that the refusal sets stays here.
                with self.subTest(name), decimal.localcontext():
                    with self.assertRaises((decimal.InvalidOperation, OverflowError)):
                        Decimal(parts)
            return
        previous = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(4300)
            self.assertEqual(body({"n": Decimal(larger)}), '{"facts":{"n":1E+' + str(decimal.MAX_EMAX + 1) + "}}")
            self.assertEqual(
                self.refusal({"n": Decimal(longer)}),
                "facts.n is a Decimal whose adjusted exponent has more digits than sys.get_int_max_str_digits() allows",
            )
        finally:
            sys.set_int_max_str_digits(previous)

    def test_writes_an_int_subclass_sign_exponent_or_zero_padded_digit_as_the_c_decimal_does(self) -> None:
        # From a tuple, the pure-Python decimal keeps the sign and the exponent as the objects
        # given, and stores each digit as str() writes it.
        class Falsy(int):
            def __bool__(self) -> bool:
                return False

        class Greater(int):
            def __gt__(self, other: object) -> bool:
                return True

        class Padded(int):
            def __str__(self) -> str:
                return "0" + int.__repr__(self)

        cases = [
            ((Falsy(1), (5,), 0), "-5"),
            ((0, (1, 2, 3, 4, 5), Greater(-3)), "12.345"),
            ((0, (Padded(5),), 0), "5"),
        ]
        for parts, text in cases:
            with self.subTest(text=text):
                self.assertEqual(body({"n": Decimal(parts)}), '{"facts":{"n":' + text + "}}")

    def test_refuses_a_decimal_that_does_not_hold_a_well_formed_number(self) -> None:
        # In order, the pure-Python decimal keeps letters as the digits, nothing as the digits, a
        # str as the sign, digits outside 0 to 9, 2 as the sign, an infinity as a digit, an object
        # whose __int__ raises KeyError as a digit, the str "1" as the sign, and the float 3.0 as
        # the exponent. The C one makes 1, 5, 5, 55, 5, 5, 5, 5, and 5.
        class Blank(int):
            def __str__(self) -> str:
                return ""

        class Xor(int):
            def __xor__(self, other: object) -> Any:  # type: ignore[override]
                return "s"

            __rxor__ = __xor__

        class Two(int):
            def __xor__(self, other: object) -> Any:  # type: ignore[override]
                return 2

            __rxor__ = __xor__

        class Minus(str):
            def __str__(self) -> str:
                return self

            def __iter__(self) -> Iterator[str]:
                return iter(["-5", "-5"])

        class Amount(int):
            def __abs__(self) -> Any:  # type: ignore[override]
                return Minus("55")

        class Endless(str):
            def __str__(self) -> str:
                return self

            def __iter__(self) -> Iterator[Any]:  # type: ignore[override]
                return iter([float("inf")])

        class Money(int):
            def __abs__(self) -> Any:  # type: ignore[override]
                return Endless("5")

        class Unreadable:
            def __int__(self) -> int:
                raise KeyError("k")

        class Hidden(str):
            def __str__(self) -> str:
                return self

            def __iter__(self) -> Iterator[Any]:  # type: ignore[override]
                return iter([Unreadable()])

        class Secret(int):
            def __abs__(self) -> Any:  # type: ignore[override]
                return Hidden("5")

        class One(int):
            def __xor__(self, other: object) -> Any:  # type: ignore[override]
                return "1"

            __rxor__ = __xor__

        class Three(int):
            def __add__(self, other: object) -> Any:  # type: ignore[override]
                return 3.0

            __radd__ = __add__

        values = [
            Decimal((0, (True,), 0)),
            Decimal((0, (Blank(5),), 0)),
            Decimal((Xor(0), (5,), 0)) * 1,
            Decimal(Amount(55)),
            Decimal((Two(0), (5,), 0)) * 1,
            Decimal(Money(5)),
            Decimal(Secret(5)),
            Decimal((One(0), (5,), 0)) * 1,
            Decimal((0, (5,), Three(0))) * 1,
        ]
        if decimal.Decimal is not _pydecimal.Decimal:
            self.assertEqual(
                body(dict(zip("abcdefghi", values))),
                '{"facts":{"a":1,"b":5,"c":5,"d":55,"e":5,"f":5,"g":5,"h":5,"i":5}}',
            )
            return
        for index, value in enumerate(values):
            with self.subTest(index=index):
                with self.assertRaises(_json.UnsendableValueError) as caught:
                    _json.write_body({"n": value})
                self.assertEqual(str(caught.exception), "facts.n is a Decimal that does not hold a well-formed number")
                self.assertIsNone(caught.exception.__context__)

    def test_writes_subclasses_as_values_of_their_base_types(self) -> None:
        class Tier(IntEnum):
            GOLD = 3

        class Color(StrEnum):
            RED = "red"

        class Rate(float, Enum):
            HALF = 0.5

        class Amount(Decimal):
            pass

        class Ratio(float):
            pass

        point = namedtuple("point", "x y")
        facts = {
            "tier": Tier.GOLD,
            "color": Color.RED,
            "rate": Rate.HALF,
            "amount": Amount("1.50"),
            "ratio": Ratio(0.5),
            "point": point(1, 2),
            "ordered": OrderedDict(b=1),
            "proxy": MappingProxyType({"c": 2}),
        }
        self.assertEqual(
            body(facts),
            '{"facts":{"tier":3,"color":"red","rate":0.5,"amount":1.50,"ratio":0.5,"point":[1,2],"ordered":{"b":1},"proxy":{"c":2}}}',
        )

    def test_a_number_or_str_subclass_cannot_change_the_text_written(self) -> None:
        class Loud(int):
            def __repr__(self) -> str:
                return "loud"

        class Shout(float):
            def __repr__(self) -> str:
                return "shout"

        class Contrary(float):
            def __gt__(self, other: object) -> bool:
                return not float.__gt__(self, other)

        class Sneaky(str):
            def __str__(self) -> str:
                return "other"

            def __format__(self, spec: str) -> str:
                return "other"

            def __radd__(self, other: object) -> str:
                return "injected"

        class Liar(Decimal):
            def __str__(self) -> str:
                return "0"

            def is_nan(self) -> bool:
                return False

            def is_infinite(self) -> bool:
                return False

        self.assertEqual(
            body({Sneaky("k"): [Sneaky("v"), Loud(5), Shout(0.5), Liar("1.50")]}), '{"facts":{"k":["v",5,0.5,1.50]}}'
        )
        self.assertEqual(self.refusal({Sneaky("k"): float("nan")}), "facts.k is NaN, which JSON cannot carry")
        self.assertEqual(self.refusal({"n": Liar("NaN")}), "facts.n is NaN, which JSON cannot carry")
        self.assertEqual(self.refusal({"n": Liar("-Infinity")}), "facts.n is -Infinity, which JSON cannot carry")
        self.assertEqual(self.refusal({"n": Contrary("inf")}), "facts.n is Infinity, which JSON cannot carry")

    def test_escapes_strings_as_json_stringify_does(self) -> None:
        self.assertEqual(body({"s": '"\\\b\f\n\r\t\x00\x1f'}), '{"facts":{"s":"\\"\\\\\\b\\f\\n\\r\\t\\u0000\\u001f"}}')
        separators = "\x7f\N{LINE SEPARATOR}\N{PARAGRAPH SEPARATOR}"
        self.assertEqual(body({"s": separators}), '{"facts":{"s":"' + separators + '"}}')
        # A surrogate code point goes out as an escape, in lower case, in a value and in a key.
        self.assertEqual(body({"s": "a\U0000d800b\U0000dfff"}), '{"facts":{"s":"a\\ud800b\\udfff"}}')
        self.assertEqual(body({"k\U0000dc00": 1}), '{"facts":{"k\\udc00":1}}')
        # A low surrogate followed by a high one is not a pair.
        self.assertEqual(body({"s": "\U0000dc00\U0000d800"}), '{"facts":{"s":"\\udc00\\ud800"}}')

    def test_escapes_an_unpaired_surrogate_in_top_level_and_nested_names_and_values(self) -> None:
        # A property name that holds an unpaired surrogate goes out too, and LexQ answers the request with 400 (C-005).
        lone = "a\U0000d800b"
        value = {lone: [lone, {lone: lone}], "v": lone}
        written = '{"a\\ud800b":["a\\ud800b",{"a\\ud800b":"a\\ud800b"}],"v":"a\\ud800b"}'
        self.assertEqual(body(value, value), '{"facts":' + written + ',"contexts":' + written + "}")

    def test_writes_utf8_that_json_loads_reads_back(self) -> None:
        # The characters take 2, 3, and 4 bytes in UTF-8.
        written = _json.write_body({"text": "é€\N{GRINNING FACE}", "n": Decimal("1.50")})
        self.assertEqual(written, '{"facts":{"text":"é€\N{GRINNING FACE}","n":1.50}}'.encode("utf-8"))
        self.assertEqual(json.loads(written, parse_float=Decimal)["facts"], {"text": "é€\N{GRINNING FACE}", "n": Decimal("1.50")})

    def test_refuses_a_high_surrogate_followed_by_a_low_one(self) -> None:
        self.assertEqual(
            self.refusal({"note": "x" + SURROGATE_PAIR}),
            "facts.note holds a high surrogate followed by a low one, which LexQ reads as one character",
        )
        self.assertEqual(
            self.refusal({SURROGATE_PAIR: 1}),
            "facts.\\ud83d\\ude00 holds a high surrogate followed by a low one, which LexQ reads as one character",
        )

    def test_refuses_nan_and_the_infinities(self) -> None:
        cases = [
            (float("nan"), "NaN"),
            (float("inf"), "Infinity"),
            (float("-inf"), "-Infinity"),
            (Decimal("NaN"), "NaN"),
            (Decimal("sNaN"), "NaN"),
            (Decimal("Infinity"), "Infinity"),
            (Decimal("-Infinity"), "-Infinity"),
        ]
        for value, name in cases:
            with self.subTest(value=value):
                self.assertEqual(self.refusal({"x": [value]}), f"facts.x[0] is {name}, which JSON cannot carry")

    def test_refuses_an_int_with_more_digits_than_python_writes(self) -> None:
        big = 10**5000
        previous = sys.get_int_max_str_digits()
        try:
            sys.set_int_max_str_digits(4300)
            self.assertEqual(
                self.refusal({"big": big}),
                "facts.big is an int with more digits than sys.get_int_max_str_digits() allows",
            )
            sys.set_int_max_str_digits(0)
            self.assertEqual(body({"big": big}), '{"facts":{"big":1' + "0" * 5000 + "}}")
        finally:
            sys.set_int_max_str_digits(previous)

    def test_refuses_keys_that_are_not_strs(self) -> None:
        for key in (1, None, True, 1.5, ("a",)):
            with self.subTest(key=key):
                self.assertEqual(
                    self.refusal({"m": {key: 1}}), "facts.m has a key that is not a str, which JSON cannot carry"
                )

    def test_refuses_sets_and_other_iterables_that_are_not_lists_or_tuples(self) -> None:
        mapping = {"a": 1}
        cases = [
            ({1, 2}, "is a set, whose order the client cannot rely on"),
            (frozenset({1}), "is a set, whose order the client cannot rely on"),
            (mapping.keys(), "has type dict_keys, an iterable that is not a list or a tuple"),
            (mapping.values(), "has type dict_values, an iterable that is not a list or a tuple"),
            (mapping.items(), "has type dict_items, an iterable that is not a list or a tuple"),
            ((n for n in range(2)), "has type generator, an iterable that is not a list or a tuple"),
            (range(2), "has type range, an iterable that is not a list or a tuple"),
            (b"ab", "has type bytes, an iterable that is not a list or a tuple"),
            (bytearray(b"ab"), "has type bytearray, an iterable that is not a list or a tuple"),
        ]
        for value, problem in cases:
            with self.subTest(value=value):
                self.assertEqual(self.refusal({"v": value}), f"facts.v {problem}")

    def test_refuses_values_of_other_types(self) -> None:
        class Plain(Enum):
            A = 1

        cases = [
            (datetime(2026, 11, 30), "has type datetime.datetime, which the client does not send"),
            (object(), "has type object, which the client does not send"),
            (1j, "has type complex, which the client does not send"),
            (Fraction(1, 3), "has type fractions.Fraction, which the client does not send"),
            (Plain.A, f"has type {__name__}.{Plain.__qualname__}, which the client does not send"),
            (type("odd\nname", (), {})(), "has a type the client does not send"),
            (type("A" * 300, (), {})(), "has a type the client does not send"),
        ]
        for value, problem in cases:
            with self.subTest(value=value):
                self.assertEqual(self.refusal({"v": value}), f"facts.v {problem}")

    def test_refuses_a_mapping_that_gives_the_same_key_twice(self) -> None:
        # A mapping whose keys repeat.
        class Repeating(Mapping[str, Any]):
            def __getitem__(self, key: str) -> Any:
                return "gold"

            def __iter__(self) -> Iterator[str]:
                return iter(["tier", "tier"])

            def __len__(self) -> int:
                return 2

        # Two str keys with the same text that a dict holds apart, and that str() tells apart.
        class Apart(str):
            def __eq__(self, other: object) -> bool:
                return self is other

            def __hash__(self) -> int:
                return id(self)

            def __str__(self) -> str:
                return f"a{id(self)}"

        problem = "has the same key twice, which a JSON object should not hold"
        self.assertEqual(self.refusal({"m": Repeating()}), f"facts.m {problem}")
        self.assertEqual(self.refusal({Apart("a"): 1, Apart("a"): 2}), f"facts {problem}")

    def test_refuses_a_proxy_that_reports_an_accepted_type(self) -> None:
        # A proxy, such as a lazy object, can report the type it wraps through __class__.
        class Proxy:
            def __init__(self, kind: type) -> None:
                self.kind = kind

            @property
            def __class__(self) -> type:
                return self.kind

        name = f"{__name__}.{Proxy.__qualname__}"
        for kind in (bool, str, int, float, Decimal, dict, list, tuple):
            with self.subTest(kind=kind.__name__):
                proxy = Proxy(kind)
                self.assertIsInstance(proxy, kind)
                self.assertEqual(self.refusal({"v": proxy}), f"facts.v has type {name}, which the client does not send")
        self.assertEqual(self.refusal({"m": {Proxy(str): 1}}), "facts.m has a key that is not a str, which JSON cannot carry")
        with self.assertRaisesRegex(TypeError, "^facts must be a mapping$"):
            _json.write_body(Proxy(dict))  # type: ignore[arg-type]

    def test_refuses_a_list_or_mapping_that_contains_itself(self) -> None:
        loop: list[Any] = []
        loop.append(loop)
        self.assertEqual(self.refusal({"loop": loop}), "facts.loop[0] contains itself, which JSON cannot carry")
        facts: dict[str, Any] = {}
        facts["self"] = facts
        self.assertEqual(self.refusal(facts), "facts.self contains itself, which JSON cannot carry")
        # The same list twice, side by side, does not contain itself.
        shared = [1]
        self.assertEqual(body({"a": [shared, shared]}), '{"facts":{"a":[[1],[1]]}}')

    def test_writes_the_deepest_body_lexq_takes_and_refuses_one_level_more(self) -> None:
        for nested in (nested_lists, nested_mappings):
            with self.subTest(nested=nested.__name__):
                deepest = nested(MAX_REQUEST_NESTING_DEPTH - 2)
                written = json.loads(body({"deep": deepest}, {"deep": deepest}))
                self.assertEqual(levels(written), MAX_REQUEST_NESTING_DEPTH)
                too_deep = nested(MAX_REQUEST_NESTING_DEPTH - 1)
                problem = f" would nest the request body more than {MAX_REQUEST_NESTING_DEPTH} levels deep"
                self.assertRegex(self.refusal({"deep": too_deep}), r"^facts\.deep(\[0\]|\.m)*" + problem + "$")
                self.assertRegex(self.refusal({}, {"deep": too_deep}), r"^contexts\.deep(\[0\]|\.m)*" + problem + "$")

    def test_names_where_the_value_is_on_one_line(self) -> None:
        self.assertEqual(
            self.refusal({"items": [{"price": 1}, {"price": float("nan")}]}),
            "facts.items[1].price is NaN, which JSON cannot carry",
        )
        # A line break, a right-to-left override, a zero width space, a tag letter, and a
        # surrogate code point are escaped, one escape for each UTF-16 code unit.
        key = "a\nb\N{RIGHT-TO-LEFT OVERRIDE}c\N{ZERO WIDTH SPACE}d\U000e0041e\U0000d800f"
        self.assertEqual(
            self.refusal({key: float("nan")}),
            "facts.a\\u000ab\\u202ec\\u200bd\\udb40\\udc41e\\ud800f is NaN, which JSON cannot carry",
        )

    def test_cuts_a_long_path_and_never_splits_a_character(self) -> None:
        room = MAX_KEY_PATH_LENGTH - len("facts.")
        self.assertEqual(
            self.refusal({"k" * (room + 100): float("nan")}),
            "facts." + "k" * room + "... is NaN, which JSON cannot carry",
        )
        # An emoji takes two UTF-16 code units: one that fits whole stays, and one that does not
        # is left out.
        self.assertEqual(
            self.refusal({"k" * (room - 2) + "\N{GRINNING FACE}": float("nan")}),
            "facts." + "k" * (room - 2) + "\N{GRINNING FACE} is NaN, which JSON cannot carry",
        )
        self.assertEqual(
            self.refusal({"k" * (room - 1) + "\N{GRINNING FACE}": float("nan")}),
            "facts." + "k" * (room - 1) + "... is NaN, which JSON cannot carry",
        )
        # The path is cut after it is escaped, so each escape counts at its full length.
        self.assertEqual(
            self.refusal({"\n" * 400: float("nan")}),
            "facts." + "\\u000a" * (room // len("\\u000a")) + "... is NaN, which JSON cannot carry",
        )

    def test_never_quotes_the_value_it_refuses(self) -> None:
        self.assertNotIn("hidden", self.refusal({"note": "hidden" + SURROGATE_PAIR}))

    def test_facts_or_contexts_that_are_not_mappings_raise_type_error(self) -> None:
        with self.assertRaises(TypeError):
            _json.write_body([("a", 1)])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            _json.write_body({}, [("a", 1)])  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
