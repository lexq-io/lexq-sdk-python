"""A call without a fallback, which both type checkers must report."""

import lexq

client = lexq.LexqClient("key")
client.execute("group", {"amount": 1})
