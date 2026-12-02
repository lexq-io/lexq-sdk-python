"""The Python client for the LexQ execution API."""

from typing import Literal

from ._client import LexqClient
from ._errors import Attempt, LexqError, Outcome, Reason
from ._result import DecisionResult, FallbackResult

Source = Literal["lexq", "fallback"]
"""Whose value a result holds: LexQ's decision, or the fallback's."""

__all__ = [
    "Attempt",
    "DecisionResult",
    "FallbackResult",
    "LexqClient",
    "LexqError",
    "Outcome",
    "Reason",
    "Source",
]
