"""The JSON tests, run again with the pure-Python implementation of decimal in place of the C one."""

import subprocess
import sys
import unittest
from pathlib import Path

# Keeps decimal from loading its C implementation, runs the JSON tests from the folder given, and
# fails when one fails or none ran.
CODE = """
import sys
sys.path.insert(0, sys.argv[1])
sys.modules["_decimal"] = None
import _pydecimal, decimal, unittest
if decimal.Decimal is not _pydecimal.Decimal:
    sys.exit("decimal is not the pure-Python implementation")
result = unittest.main(module=None, argv=["unittest", "test_json_read", "test_json_write"], exit=False).result
sys.exit(0 if result.wasSuccessful() and result.testsRun > 0 else 1)
"""


class PurePythonDecimalTest(unittest.TestCase):
    def test_the_json_tests_pass_with_the_pure_python_decimal(self) -> None:
        folder = str(Path(__file__).parent)
        # The child starts in this process's working directory, so that a relative PYTHONPATH
        # finds the same lexq.
        result = subprocess.run([sys.executable, "-c", CODE, folder], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
