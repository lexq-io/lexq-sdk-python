"""Writes src/lexq/_contract.py from spec/values.json, the values of the version of the LexQ
SDK specification that spec/spec.lock records, and from the version in pyproject.toml. Run it
from the repository root, or pass the root as the last argument:

    python scripts/generate_contract.py [repository root]
    python scripts/generate_contract.py --check [repository root]

The first command writes src/lexq/_contract.py. The second writes nothing, and fails when
that file is missing or is not, byte for byte, what the first command would write. When the
file is there but differs, it also prints the difference. Both fail unless spec/values.json
is strict JSON and holds every constant, default, and error code that the tables below name,
each in the form the tables need. Both also fail when spec/values.json holds a default that
DEFAULTS leaves out, when its backoff does not have one range for each attempt after the
first, or when pyproject.toml has no version in VERSION_FORM.
"""

import difflib
import json
import re
import sys
import textwrap
import tomllib
from pathlib import Path
from typing import Any, NoReturn

VALUES = "spec/values.json"
PYPROJECT = "pyproject.toml"
TARGET = "src/lexq/_contract.py"
USAGE = "Usage: python scripts/generate_contract.py [--check] [repository root]"

# The LexQ constants that _contract.py carries, under the names LexQ gives them, and what
# each one is. An error code in braces, such as {C-012}, is written with the HTTP status
# that spec/values.json gives it, as 400 (C-012).
CONSTANTS = {
    "MAX_REQUEST_NESTING_DEPTH": (
        "How many levels of objects and lists a request body may nest, counting the body's"
        " outermost braces. LexQ answers a deeper body with {C-012}."
    ),
}

# Every default in spec/values.json, by its key there, with the kind of value it holds and
# what it is. _contract.py names each one by its key in upper snake case, so deadlineMs
# becomes DEADLINE_MS.
DEFAULTS = {
    "baseUrl": ("url", "Where calls go unless the client is given another base URL."),
    "deadlineMs": (
        "int",
        "The deadline for a call, in milliseconds. It covers every attempt and every wait"
        " between attempts.",
    ),
    "attemptTimeoutMs": (
        "int",
        "The timeout for one attempt while retries are on, in milliseconds. With retries"
        " off, a call makes one attempt, and that attempt's timeout is the whole deadline.",
    ),
    "maxAttempts": ("int", "The most attempts a call makes, counting the first."),
    "backoff": (
        "ranges",
        "The backoff before the next attempt, in milliseconds: the first range applies"
        " after the first failed attempt, the second after the second, and so on.",
    ),
    "rateLimitWait": (
        "range",
        "The wait after a 429 that has no Retry-After, in milliseconds.",
    ),
    "keyInUseWait": ("range", "The wait after I-002, in milliseconds."),
    "breakerThreshold": ("int", "How many counted calls in a row open the breaker."),
    "breakerCooldownMs": (
        "int",
        "How long the breaker stays open before it lets a trial call through, in"
        " milliseconds.",
    ),
    "maxResponseBytes": ("int", "The largest response body the client reads, in bytes."),
    "maxResponseNestingDepth": (
        "int",
        "How many levels of objects and lists a response body may nest, counting the body's"
        " outermost braces. A deeper body is a failure that keeps its status.",
    ),
    "maxResponseNumberLength": (
        "int",
        "The longest number a response body may hold, in characters as the body writes it,"
        " its sign, decimal point, and exponent included. A body with a longer number is a"
        " failure that keeps its status.",
    ),
    "maxMessageLength": (
        "int",
        "The longest part of LexQ's message that an error message keeps, in UTF-16 code"
        " units.",
    ),
    "maxKeyPathLength": (
        "int",
        "The longest key path that an error message keeps, in UTF-16 code units.",
    ),
    "maxErrorCodeLength": (
        "int",
        "The longest errorCode that an error keeps, in characters.",
    ),
    "maxTraceIdLength": (
        "int",
        "The longest trace ID of a failed execution that an error keeps, in characters.",
    ),
}

# The Python type each kind of default has in _contract.py, and the form spec/values.json
# must give it.
RANGE_FORM = "only minMs and maxMs, positive integers with minMs no larger than maxMs"
KINDS = {
    "url": ("str", "an https:// URL of printable ASCII characters other than space"),
    "int": ("int", "a positive integer"),
    "range": ("Range", f"an object with {RANGE_FORM}"),
    "ranges": ("tuple[Range, ...]", f"a non-empty list of objects, each with {RANGE_FORM}"),
}

CODE = re.compile(r"\b[A-Z]{1,4}-\d{3}\b")
CODE_WITH_STATUS = re.compile(r"\{([A-Z]{1,4}-\d{3})\}")

# The characters a version in pyproject.toml may hold: those of a PEP 440 version, every one of
# which a User-Agent header can carry.
VERSION_FORM = re.compile(r"[0-9A-Za-z.!+_-]+")


def main(args: list[str]) -> None:
    check = "--check" in args
    rest = [arg for arg in args if arg != "--check"]
    if len(rest) > 1 or any(arg.startswith("-") for arg in rest):
        fail([USAGE])
    root = Path(rest[0] if rest else ".")
    version = read_version(root / PYPROJECT)
    rendered = render(*read(root / VALUES), version)
    target = root / TARGET
    summary = f"LexQ constants: {len(CONSTANTS)}, defaults: {len(DEFAULTS)}, package version: {version}."
    if not check:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8", newline="\n")
        print(f"Wrote {TARGET} from {VALUES} and {PYPROJECT}: {summary}")
        return
    try:
        current = target.read_bytes()
    except FileNotFoundError:
        fail([f"{TARGET} is missing. Run python scripts/generate_contract.py to write it."])
    if current != rendered.encode("utf-8"):
        difference = difflib.unified_diff(
            current.decode("utf-8", errors="replace").splitlines(keepends=True),
            rendered.splitlines(keepends=True),
            f"{TARGET} as it is",
            f"{TARGET} as {VALUES} makes it",
        )
        fail(
            [
                f"{TARGET} does not match {VALUES} and {PYPROJECT}. It was edited by hand, or not"
                " written again after spec/values.json, the version in pyproject.toml, or this"
                " script changed. Run python scripts/generate_contract.py to write it.",
                "".join(difference).rstrip("\n"),
            ]
        )
    print(f"{TARGET} matches {VALUES} and {PYPROJECT}: {summary}")


def read_version(path: Path) -> str:
    """The version in pyproject.toml, after checking that it is in VERSION_FORM."""
    try:
        with path.open("rb") as file:
            document = tomllib.load(file)
    except FileNotFoundError:
        fail([f"{PYPROJECT} is missing."])
    except tomllib.TOMLDecodeError as error:
        fail([f"{PYPROJECT} is not valid TOML: {error}"])
    project = document.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not VERSION_FORM.fullmatch(version):
        fail(
            [
                f"{PYPROJECT} has no version in [project] made only of ASCII letters, digits,"
                " and the characters . ! + _ -"
            ]
        )
    return version


def read(path: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, int]]:
    """
    The constants, the defaults, and the HTTP status of each error code in spec/values.json,
    after checking that every value the tables name is there in the form they need.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        fail([f"{VALUES} is missing. It belongs in spec/ with spec/SPEC.md and spec/spec.lock."])
    try:
        document = json.loads(text, object_pairs_hook=unique_keys, parse_constant=no_constant)
    except ValueError as error:
        fail([f"{VALUES} is not strict JSON: {error}"])

    top = document if isinstance(document, dict) else {}
    constants = top.get("constants")
    constants = constants if isinstance(constants, dict) else {}
    defaults = top.get("defaults")
    defaults = defaults if isinstance(defaults, dict) else {}
    statuses: dict[str, int] = {}
    entries = top.get("errorCodes")
    for entry in entries if isinstance(entries, list) else []:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("code"), str)
            and is_positive_int(entry.get("httpStatus"))
        ):
            statuses[entry["code"]] = entry["httpStatus"]

    failures = []
    for name, doc in CONSTANTS.items():
        if not is_positive_int(constants.get(name)):
            failures.append(f"Constant {name} is missing or not a positive integer.")
        failures += missing_codes(f"constant {name}", doc, statuses)
    for key in defaults:
        if key not in DEFAULTS:
            failures.append(f"Default {key} is not in DEFAULTS in this script.")
    for key, (kind, doc) in DEFAULTS.items():
        if not fits(kind, defaults.get(key)):
            failures.append(f"Default {key} is missing or not {KINDS[kind][1]}.")
        failures += missing_codes(f"default {key}", doc, statuses)
    backoff, attempts = defaults.get("backoff"), defaults.get("maxAttempts")
    if fits("ranges", backoff) and is_positive_int(attempts) and len(backoff) != attempts - 1:
        failures.append(
            "Default backoff must have one range for each attempt after the first:"
            f" maxAttempts {attempts} needs {attempts - 1}, and backoff has {len(backoff)}."
        )
    if failures:
        fail([f"{VALUES} and the tables in this script do not match:", *failures])
    return constants, defaults, statuses


def missing_codes(what: str, doc: str, statuses: dict[str, int]) -> list[str]:
    """A failure for each error code the description names that spec/values.json lacks."""
    return [
        f"Error code {code}, which the description of {what} names, is missing or has no status."
        for code in dict.fromkeys(CODE.findall(doc))
        if code not in statuses
    ]


def render(
    constants: dict[str, Any], defaults: dict[str, Any], statuses: dict[str, int], version: str
) -> str:
    lines = [
        "# Generated by scripts/generate_contract.py from spec/values.json and pyproject.toml.",
        "# Do not edit.",
        '"""The values of the LexQ SDK specification that the client uses, and the version of this',
        'package."""',
        "",
        "from typing import Final, NamedTuple",
        "",
        "",
        "class Range(NamedTuple):",
        '    """The bounds of a random wait, in milliseconds."""',
        "",
        "    min_ms: int",
        "    max_ms: int",
        "",
    ]
    for name, doc in CONSTANTS.items():
        lines += ["", *comment(doc, statuses), f"{name}: Final[int] = {constants[name]}"]
    for key, (kind, doc) in DEFAULTS.items():
        lines += [
            "",
            *comment(doc, statuses),
            f"{upper_snake(key)}: Final[{KINDS[kind][0]}] = {literal(kind, defaults[key])}",
        ]
    lines += [
        "",
        "# The version in pyproject.toml, which the client sends in its User-Agent.",
        # VERSION_FORM leaves only characters that json.dumps writes as a Python string literal too.
        f"PACKAGE_VERSION: Final[str] = {json.dumps(version)}",
    ]
    return "\n".join(lines) + "\n"


def comment(doc: str, statuses: dict[str, int]) -> list[str]:
    text = CODE_WITH_STATUS.sub(lambda match: f"{statuses[match[1]]} ({match[1]})", doc)
    return textwrap.wrap(
        text,
        width=88,
        initial_indent="# ",
        subsequent_indent="# ",
        break_long_words=False,
        break_on_hyphens=False,
    )


def literal(kind: str, value: Any) -> str:
    if kind == "url":
        # The URL is printable ASCII, which json.dumps writes as a Python string literal too.
        return json.dumps(value)
    if kind == "int":
        return str(value)
    if kind == "range":
        return f"Range({value['minMs']}, {value['maxMs']})"
    items = [literal("range", item) for item in value]
    return "(" + ", ".join(items) + ("," if len(items) == 1 else "") + ")"


def upper_snake(key: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).upper()


def is_positive_int(value: object) -> bool:
    # type() and not isinstance(), because bool is a subclass of int.
    return type(value) is int and value > 0


def is_range(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == {"minMs", "maxMs"}
        and is_positive_int(value["minMs"])
        and is_positive_int(value["maxMs"])
        and value["minMs"] <= value["maxMs"]
    )


def fits(kind: str, value: object) -> bool:
    if kind == "url":
        return (
            isinstance(value, str)
            and value.startswith("https://")
            and all("!" <= char <= "~" for char in value)
        )
    if kind == "int":
        return is_positive_int(value)
    if kind == "range":
        return is_range(value)
    return isinstance(value, list) and bool(value) and all(is_range(item) for item in value)


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object from its members, refusing a name that appears twice."""
    members: dict[str, Any] = {}
    for name, value in pairs:
        if name in members:
            raise ValueError(f"the name {name!r} appears twice in one object")
        members[name] = value
    return members


def no_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not a JSON number")


def fail(failures: list[str]) -> NoReturn:
    for failure in failures:
        print(failure, file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
