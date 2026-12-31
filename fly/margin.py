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
    if notional is None:
        return ordered
    if notional < ZERO:
        raise ValueError("INVALID_NOTIONAL")
    return [(lower, leverage) for lower, leverage in ordered if lower <= notional]


def max_leverage(notional: Decimal, tiers: list) -> Decimal:
    return _active_tiers(decimal(notional), tiers)[-1][1]


def _next_segment(lower, leverage, previous_rate, deduction):
    rate = Decimal(1) / (2 * leverage)
    return rate, deduction + lower * (rate - previous_rate)


def maintenance(notional: Decimal, tiers: list) -> Decimal:
    notional = decimal(notional)
    with localcontext(CONTEXT):
        rate = deduction = ZERO
        for lower, leverage in _active_tiers(notional, tiers):
            rate, deduction = _next_segment(lower, leverage, rate, deduction)
        return max(ZERO, notional * rate - deduction)


def liquidation_price(account, mark: Decimal, tiers: list) -> Decimal | None:
    """Positive equity = maintenance boundary for one signed cross position.

    The account includes paid fees and funding. Only the mark moves. Initial
    margin, outstanding unfilled orders and a chosen leverage do not enter
    this boundary. As in Hyper-Echo's liquidation_prices, no trigger is None.
    """
    if not account.qty:
        return None
    with localcontext(CONTEXT):
        mark = positive(mark)
        side = 1 if account.qty > 0 else -1
        intercept = account.equity(mark) - account.qty * mark
        # At notional n: equity = intercept + side*n, maintenance = rate*n - deduction.
        # Follow the continuous schedule until the root lands inside its own tier.
        root = rate = deduction = ZERO
        for lower, leverage in _active_tiers(None, tiers):
            if root < lower:
                break
            rate, deduction = _next_segment(lower, leverage, rate, deduction)
            if rate >= 1:
                raise ValueError("INVALID_TIERS")
            root = (intercept + deduction) / (rate - side)
        return root / abs(account.qty) if root > ZERO else None
