"""What execute returns: LexQ's decision, or the fallback's value with the error."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Generic, Literal, TypeVar, final

from ._errors import LexqError

T = TypeVar("T")

_EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})
# totalProcessingTimeMs must fit in a signed 64-bit integer.
_LONG = 2**63


class NotADecision(Exception):
    """The data of a 2xx SUCCESS answer that cannot be a decision. The message says what is
    wrong, in words the client wrote, and never quotes the data."""


@final
@dataclass(frozen=True, slots=True, repr=False)
class DecisionResult:
    """LexQ's decision.

    data holds every field of LexQ's data, read-only at the top. A JSON object in it is a dict,
    a JSON list a list, and a number a Decimal, except totalProcessingTimeMs, an int. The fields
    the specification names are also the properties below.
    """

    data: Mapping[str, Any]
    source: Literal["lexq"] = field(default="lexq", init=False)

    @property
    def trace_id(self) -> str:
        """The execution's audit handle. Store it with the record the decision applies to."""
        value: str = self.data["traceId"]
        return value

    @property
    def executed_at(self) -> str:
        """When LexQ made the decision, as LexQ wrote it."""
        value: str = self.data["executedAt"]
        return value

    @property
    def total_processing_time_ms(self) -> int:
        value: int = self.data["totalProcessingTimeMs"]
        return value

    @property
    def input_facts(self) -> Mapping[str, Any]:
        """The facts as LexQ received them."""
        return self.data.get("inputFacts") or _EMPTY_MAPPING

    @property
    def mutated_facts(self) -> Mapping[str, Any]:
        """The new value of each fact the request sent that a rule changed."""
        return self.data.get("mutatedFacts") or _EMPTY_MAPPING

    @property
    def generated_variables(self) -> Mapping[str, Any]:
        """The keys the request did not send, such as a SET_FACT target, and keys that only
        describe the decision, such as paymentAmount__delta."""
        return self.data.get("generatedVariables") or _EMPTY_MAPPING

    @property
    def input_contexts(self) -> Mapping[str, Any]:
        return self.data.get("inputContexts") or _EMPTY_MAPPING

    @property
    def execution_traces(self) -> Sequence[Mapping[str, Any]]:
        return self.data.get("executionTraces") or ()

    @property
    def decision_traces(self) -> Sequence[Mapping[str, Any]]:
        return self.data.get("decisionTraces") or ()

    def __repr__(self) -> str:
        # The trace ID alone: the data holds the facts, which a log should not. repr() escapes
        # every character that str.isprintable() rejects, so the text stays on one line.
        return f"DecisionResult(trace_id={self.trace_id!r})"

    def __reduce__(self) -> tuple[Any, ...]:
        # A read-only mapping cannot be pickled, so the data travels as a dict.
        return (_restore, (dict(self.data),))


def _restore(data: dict[str, Any]) -> DecisionResult:
    return DecisionResult(MappingProxyType(data))


@final
@dataclass(frozen=True, slots=True, repr=False)
class FallbackResult(Generic[T]):
    """The value the fallback returned, with the error that sent the call to it."""

    value: T
    error: LexqError
    source: Literal["fallback"] = field(default="fallback", init=False)

    def __repr__(self) -> str:
        # The reason alone: the value is the caller's, and may hold anything.
        return f"FallbackResult(reason={self.error.reason!r})"


def decision(data: Mapping[str, Any]) -> DecisionResult:
    """The decision that the data of a 2xx SUCCESS answer holds. Raises NotADecision when
    traceId, executedAt, or totalProcessingTimeMs is missing, or when a field the specification
    names holds a value it cannot have."""
    trace_id = data.get("traceId")
    if not isinstance(trace_id, str) or not trace_id:
        raise NotADecision("without a traceId")
    executed_at = data.get("executedAt")
    if not isinstance(executed_at, str) or not executed_at:
        raise NotADecision("without executedAt")
    time_ms = data.get("totalProcessingTimeMs")
    if not isinstance(time_ms, Decimal):
        raise NotADecision("whose totalProcessingTimeMs is not a number")
    # The range comes before int(), which would write out every digit of 1E+999999999.
    if not -_LONG <= time_ms < _LONG or time_ms != time_ms.to_integral_value():
        raise NotADecision("whose totalProcessingTimeMs is not a whole number that fits in 64 bits")
    for name in ("inputFacts", "inputContexts", "mutatedFacts", "generatedVariables"):
        if data.get(name) is not None and not isinstance(data[name], dict):
            raise NotADecision(f"whose {name} is not an object")
    for name in ("executionTraces", "decisionTraces"):
        traces = data.get(name)
        if traces is not None and (
            not isinstance(traces, list) or not all(isinstance(trace, dict) for trace in traces)
        ):
            raise NotADecision(f"whose {name} is not a list of objects")
    copy = dict(data)
    copy["totalProcessingTimeMs"] = int(time_ms)
    return DecisionResult(MappingProxyType(copy))
