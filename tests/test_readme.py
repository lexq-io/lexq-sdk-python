"""The example in README.md runs and does what the README says it does. The README's only relative
links are in-page ones, and its blob, tree, raw, and blame URLs of this repository name the
version's tag."""

import os
import re
import tomllib
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest import mock

from fake_lexq import FakeLexq, client_for, decision, error

import lexq

README = Path(__file__).parent.parent / "README.md"
PYPROJECT = Path(__file__).parent.parent / "pyproject.toml"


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

    def test_no_link_is_relative_except_in_page_and_every_file_url_names_the_version_tag(self) -> None:
        # PyPI shows the README of each version as that version's page, where a link relative to
        # the repository leads nowhere, and a link to a file on main shows later versions of it.
        version = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["version"]
        readme = README.read_text(encoding="utf-8")
        # Every blob, tree, raw, or blame URL of this repository, in a link or not. GitHub leaves
        # trailing punctuation out of a bare URL, so the comparison does too.
        file_url = re.compile(
            r"(?:github\.com/lexq-io/lexq-sdk-python/(?:blob|tree|raw|blame)"
            r"|raw\.githubusercontent\.com/lexq-io/lexq-sdk-python)"
            r"""(?:/refs/(?:tags|heads))?/([^/\s#?)\]|<>"']+)""",
            re.IGNORECASE,
        )
        refs = [ref.rstrip("?!.,:*_~") for ref in file_url.findall(readme)]
        self.assertGreater(len(refs), 0)
        self.assertEqual([ref for ref in refs if ref != f"v{version}"], [])
        # Code is not a link, even where it looks like one, as in d["k"](1). A line can start with
        # quote and list markers, and a code span can go on to the next line of its paragraph. A
        # code span becomes a word, so that a label such as [`execute`] stays a label.
        markers = r"^(?:[ \t>]|[-+*][ \t]|\d{1,9}[.)][ \t])*"
        text = re.sub(markers + r"(```|~~~).*?^[ \t>]*\1", "", readme, flags=re.MULTILINE | re.DOTALL)
        text = re.sub(r"``.*?``|`(?:[^`\n]|\n(?![ \t>]*\n))*`", "code", text, flags=re.DOTALL)
        inline = re.findall(r"\]\(\s*<?([^)\s>]+)", text)
        # A reference definition, at any depth of quotes and lists, but not a footnote like [^1]:
        reference = re.findall(markers + r"\[[^\]^][^\]]*\]:\s*<?([^\s>]+)", text, re.MULTILINE)
        html = re.findall(r"""(?:href|src)\s*=\s*["']?([^"'\s>]+)""", text, re.IGNORECASE)
        targets = inline + reference + html
        self.assertGreater(len(targets), 10)
        # A target with no scheme, such as CONTRACT.md, is relative, unless it starts with #.
        relative = [t for t in targets if not re.match(r"[a-z][a-z0-9+.-]*:|#", t, re.IGNORECASE)]
        self.assertEqual(relative, [])


if __name__ == "__main__":
    unittest.main()
