"""The example in README.md runs, and does what the README says it does."""

import os
import re
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

from fake_lexq import FakeLexq, client_for, decision, error

import lexq

README = Path(__file__).parent.parent / "README.md"


def example() -> str:
    blocks = re.findall(r"```python\n(.*?)```", README.read_text(encoding="utf-8"), re.DOTALL)
    assert len(blocks) == 1, f"README.md holds {len(blocks)} Python examples"
    return blocks[0]


def run(answer: Any) -> tuple[dict[str, Any], FakeLexq]:
    """Runs the example against a fake LexQ that gives the answer, and returns its variables."""
    fake = FakeLexq(answer)
    # Made before the example's LexqClient is replaced, which client_for() calls.
    made = client_for(fake)

    def client(api_key: str, **options: Any) -> lexq.LexqClient:
        return made

    names: dict[str, Any] = {"group_id": "group-1", "customer_key": "customer-1", "order_id": 42}
    with fake, mock.patch.dict(os.environ, {"LEXQ_API_KEY": "key"}), mock.patch.object(lexq, "LexqClient", client):
        exec(compile(example(), str(README), "exec"), names)
    return names, fake


class ReadmeTest(unittest.TestCase):
    def test_the_example_sends_what_it_says_and_reads_the_new_value_from_the_mutated_facts(self) -> None:
        names, fake = run(decision({"mutatedFacts": {"paymentAmount": 135000}}))
        self.assertEqual(names["charge"], Decimal(135000))
        self.assertFalse(names["blocked"])
        request = fake.received[0]
        self.assertEqual(request.headers["idempotency-key"], "checkout-42")
        self.assertEqual(
            request.body, b'{"facts":{"paymentAmount":150000,"customerTier":"VIP"},"contexts":{"trafficKey":"customer-1"}}'
        )

    def test_the_block_check_of_the_example_finds_a_block_in_every_layer(self) -> None:
        for layer in ("inputFacts", "mutatedFacts", "generatedVariables"):
            with self.subTest(layer=layer):
                names, _ = run(decision({layer: {"isBlocked": True}}))
                self.assertTrue(names["blocked"])
        names, _ = run(decision({"inputFacts": {"isBlocked": False}}))
        self.assertFalse(names["blocked"])

    def test_the_example_charges_the_full_amount_when_the_call_fails(self) -> None:
        names, _ = run(error(400, "P-015"))
        self.assertEqual(names["charge"], Decimal(150000))
        self.assertEqual(names["result"].error.error_code, "P-015")


if __name__ == "__main__":
    unittest.main()
