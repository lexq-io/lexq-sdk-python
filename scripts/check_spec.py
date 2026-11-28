"""Checks that the copies in spec/ match the SHA-256 values in spec/spec.lock, and that
CONTRACT.md names the version spec.lock records. Run it from the repository root, or pass
the root as the only argument:

    python scripts/check_spec.py [repository root]

It fails when spec/ does not hold exactly SPEC.md, values.json, and spec.lock, each a
regular file; when spec.lock does not record exactly one version and one SHA-256 for each
copy; when a copy's SHA-256 differs from the one spec.lock records; or when CONTRACT.md
does not contain exactly one string of the form v1.2.3, or that string is not the version
spec.lock records.
"""

import hashlib
import re
import stat
import sys
from pathlib import Path
from typing import NoReturn

COPIES = ("SPEC.md", "values.json")
LOCK = "spec.lock"

# A version as CONTRACT.md writes it, such as v1.2.3. It matches a version that ends a
# sentence, and it does not match v1.2.3-rc1, v1.2.3.4, or v01.2.3.
VERSION = re.compile(
    r"(?<![\w.-])v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?![\w-]|\.\d)", re.ASCII
)
LOCK_VERSION = re.compile(r'"version"\s*:\s*"([^"\\]*)"', re.ASCII)


def main(args: list[str]) -> None:
    if len(args) > 1:
        fail(["Usage: python scripts/check_spec.py [repository root]"])
    root = Path(args[0] if args else ".")
    spec = root / "spec"
    failures: list[str] = []

    if spec.is_symlink() or not spec.is_dir():
        fail(["spec/ is missing, or it is not a directory."])
    expected = {*COPIES, LOCK}
    names = {entry.name for entry in spec.iterdir()}
    if names != expected:
        failures.append(f"spec/ must hold exactly {sorted(expected)}, but it holds {sorted(names)}.")
    for name in sorted(names & expected):
        if not stat.S_ISREG((spec / name).lstat().st_mode):
            failures.append(f"spec/{name} is not a regular file.")
    if failures:
        fail(failures)

    lock = read(spec / LOCK)
    lock_version = only(LOCK_VERSION, lock, '"version" in spec/spec.lock', failures)
    for name in COPIES:
        recorded = re.compile(
            '"' + re.escape(name) + r'"\s*:\s*\{\s*"sha256"\s*:\s*"([0-9a-f]{64})"\s*}', re.ASCII
        )
        want = only(recorded, lock, f"The SHA-256 of {name} in spec/spec.lock", failures)
        have = hashlib.sha256((spec / name).read_bytes()).hexdigest()
        if want is not None and want != have:
            failures.append(f"spec/{name} has SHA-256 {have}, but spec/spec.lock records {want}.")

    named = only(VERSION, read(root / "CONTRACT.md"), "A version in CONTRACT.md", failures)
    if named is not None and lock_version is not None and named != lock_version:
        failures.append(f"CONTRACT.md names {named}, but spec/spec.lock records {lock_version}.")

    if failures:
        fail(failures)
    print(f"spec/ matches spec/spec.lock for {named}, the version CONTRACT.md names.")


def only(pattern: re.Pattern[str], text: str, what: str, failures: list[str]) -> str | None:
    """
    The one match of the pattern in the text: its first group, or the whole match. When the
    pattern does not match exactly once, it adds a failure and returns None.
    """
    found = [match.group(1) if pattern.groups else match.group(0) for match in pattern.finditer(text)]
    if len(found) != 1:
        failures.append(
            f"{what} must appear exactly once, but {len(found)} were found"
            + ("." if not found else f": {found}.")
        )
        return None
    return found[0]


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        fail([f"{path} is missing."])


def fail(failures: list[str]) -> NoReturn:
    for failure in failures:
        print(failure, file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main(sys.argv[1:])
