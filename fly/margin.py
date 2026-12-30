"""Hyper-Echo f0fb9c37 hyper/execution/mirror/margin.py:44–57.

Keep the continuous tier deduction in maintenance, validate every tier and
expose the active tier's leverage independently of account policy.
"""

from decimal import Decimal, localcontext

from .precision import CONTEXT, ZERO, decimal, positive


def _active_tiers(notional, tiers):
    if not isinstance(tiers, list) or not tiers:
        raise ValueError("MISSING_TIERS")
    ordered = []
    for tier in tiers:
        if not isinstance(tier, dict) or set(tier) != {"lowerBound", "maxLeverage"}:
            raise ValueError("INVALID_TIERS")
        ordered.append((decimal(tier["lowerBound"]), positive(tier["maxLeverage"])))
    ordered.sort()
    if ordered[0][0] != ZERO or any(
        lower == previous or leverage > prior
        for (previous, prior), (lower, leverage) in zip(ordered, ordered[1:])
    ):
        raise ValueError("INVALID_TIERS")
    if notional < ZERO:
        raise ValueError("INVALID_NOTIONAL")
    return [(lower, leverage) for lower, leverage in ordered if lower <= notional]


def max_leverage(notional: Decimal, tiers: list) -> Decimal:
    return _active_tiers(decimal(notional), tiers)[-1][1]


def maintenance(notional: Decimal, tiers: list) -> Decimal:
    notional = decimal(notional)
    with localcontext(CONTEXT):
        previous_rate = deduction = ZERO
        for lower, leverage in _active_tiers(notional, tiers):
            rate = Decimal(1) / (2 * leverage)
            deduction += lower * (rate - previous_rate)
            previous_rate = rate
        return max(ZERO, notional * previous_rate - deduction)
