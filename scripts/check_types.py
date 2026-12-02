"""Runs mypy and pyright on the files in tests/typecheck, and fails unless each checker accepts
with_fallback.py and reports the missing fallback in missing_fallback.py.

Run it from the repository root with Python 3.11 or later, after installing the package and the
tools in requirements/typecheck.txt:

    python scripts/check_types.py
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "tests" / "typecheck"
ACCEPTED = "with_fallback.py"
REPORTED = "missing_fallback.py"
MISSING = {
    "mypy": 'Missing named argument "fallback"',
    "pyright": 'Argument missing for parameter "fallback"',
}


def main() -> None:
    failures: list[str] = []
    # The checkers run on copies outside the repository, so that each reads the installed
    # package, as a caller's code does. Inside it, pyright finds pyproject.toml and also looks
    # for imports in src.
    with tempfile.TemporaryDirectory() as folder:
        for name in (ACCEPTED, REPORTED):
            shutil.copy(SAMPLES / name, folder)
        checkers = {
            "mypy": ["mypy", "--strict", "--cache-dir", str(Path(folder) / ".mypy_cache")],
            "pyright": ["pyright", "--pythonpath", sys.executable],
        }
        # The pyright wheel would otherwise ask PyPI for its latest version on every run.
        env = {**os.environ, "PYRIGHT_PYTHON_IGNORE_WARNINGS": "1"}
        for checker, command in checkers.items():
            accepted = run(command, ACCEPTED, folder, env)
            if accepted.returncode != 0:
                failures.append(f"{checker} rejected {ACCEPTED}:\n{accepted.stdout}{accepted.stderr}")
            reported = run(command, REPORTED, folder, env)
            if reported.returncode == 0 or MISSING[checker] not in reported.stdout:
                failures.append(f"{checker} did not report the missing fallback in {REPORTED}:\n{reported.stdout}{reported.stderr}")
            elif accepted.returncode == 0:
                print(f"{checker} accepts {ACCEPTED} and reports the missing fallback in {REPORTED}.")
    if failures:
        sys.exit("\n\n".join(failures))


def run(command: list[str], name: str, folder: str, env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run([sys.executable, "-m", *command, name], cwd=folder, capture_output=True, text=True, env=env, timeout=600)


if __name__ == "__main__":
    main()
