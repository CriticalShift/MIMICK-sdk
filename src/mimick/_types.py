"""The closed sets of words the SDK takes and returns, and limits."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias

# "none" is for a step its framework gives no outcome, such as an OpenHTF group.
Outcome: TypeAlias = Literal["pass", "fail", "error", "aborted", "skip", "inconclusive", "none"]
Verdict: TypeAlias = Literal["pass", "fail", "marginal", "unset"]
Level: TypeAlias = Literal["debug", "info", "warn", "error"]
# What caused a fail or an error.
ErrorSource: TypeAlias = Literal["unit", "test", "infrastructure"]

# (lower, upper) inside which a passing value is not marginal.
MarginalLimits: TypeAlias = tuple[float | None, float | None]


@dataclass(frozen=True)
class Limits:
    """The inclusive limits a value is judged against. None is no limit."""

    lower: float | None = None
    upper: float | None = None
    marginal: MarginalLimits | None = None

    def judge(self, value: float) -> Verdict:
        marginal_lower, marginal_upper = self.marginal or (None, None)
        if all(limit is None for limit in (self.lower, self.upper, marginal_lower, marginal_upper)):
            return "unset"
        if _outside(value, self.lower, self.upper):
            return "fail"
        if _outside(value, marginal_lower, marginal_upper):
            return "marginal"
        return "pass"


def _outside(value: float, lower: float | None, upper: float | None) -> bool:
    return (lower is not None and value < lower) or (upper is not None and value > upper)
