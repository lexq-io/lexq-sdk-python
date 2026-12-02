"""A call that both type checkers must accept, with a result whose source narrows its type."""

from typing import assert_type

import lexq

client = lexq.LexqClient("key")


def fallback(error: lexq.LexqError) -> str:
    return error.reason


result = client.execute("group", {"amount": 1}, fallback=fallback, contexts={"trafficKey": "k"})
if result.source == "lexq":
    assert_type(result, lexq.DecisionResult)
    trace_id: str = result.trace_id
    amount = result.input_facts.get("amount")
else:
    assert_type(result, lexq.FallbackResult[str])
    value: str = result.value
    reason: lexq.Reason = result.error.reason
    outcomes: list[lexq.Outcome] = [attempt.outcome for attempt in result.error.attempts]
