"""src/lexq/_contract.py is what scripts/generate_contract.py writes from spec/values.json and
pyproject.toml, and the package these tests import holds that file unchanged."""

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GENERATED = ROOT / "src" / "lexq" / "_contract.py"


class GeneratedContractTest(unittest.TestCase):
    def test_contract_is_what_the_script_writes_from_spec_values(self) -> None:
        script = ROOT / "scripts" / "generate_contract.py"
        result = subprocess.run(
            [sys.executable, str(script), "--check", str(ROOT)],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_package_holds_the_generated_contract(self) -> None:
        from lexq import _contract

        if Path(_contract.__file__).read_bytes() != GENERATED.read_bytes():
            self.fail(
                f"{_contract.__file__} differs from src/lexq/_contract.py. Build the package"
                " and install it again."
            )


if __name__ == "__main__":
    unittest.main()
