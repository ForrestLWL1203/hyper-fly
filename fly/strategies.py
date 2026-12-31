"""Versioned BTC paper presets. Each Init embeds a complete immutable copy."""

from decimal import Decimal

STRATEGIES = ("conservative", "aggressive")
_LIMITS = {
    "conservative": ("0.20", "0.60", "0.005", 2),
    "aggressive": ("1.00", "5.00", "0.02", 5),
}


def payload(strategy, *, first_multiple=None, exposure_multiple=None, risk_fraction=None):
    """Optional experiment overrides are applied only at a new, flat start."""
    from .model import Config, check
    from .precision import positive

    check(strategy in STRATEGIES, "INVALID_STRATEGY")
    first, exposure, fraction, adverse_limit = _LIMITS[strategy]
    first = positive(first if first_multiple is None else first_multiple)
    exposure = positive(exposure if exposure_multiple is None else exposure_multiple)
    fraction = positive(fraction if risk_fraction is None else risk_fraction)
    result = dict(
        strategy=strategy,
        adverse_limit=adverse_limit,
        execution_version=2,
        initial_cash="5000",
        sz_decimals=5,
        min_notional="10",
        maker_rate="0.00015",
        taker_rate="0.00045",
        # Only historical order policies use this fixed value. New rounds
        # carry their own leverage. Public meta refreshes the seed tiers.
        leverage="5",
        tiers=[dict(lowerBound="0", maxLeverage="40"), dict(lowerBound="150000000", maxLeverage="20")],
        first_multiple=format(first, "f"),
        exposure_target=format(exposure, "f"),
        exposure_hard=format(exposure * Decimal("1.10"), "f"),
        risk_target=dict(mode="equity_fraction", value=format(fraction, "f")),
        risk_buffer=dict(mode="fixed_usd", value="0"),
        # 10 bps stress scenario is an experiment assumption, not an execution guarantee.
        stress_bps="10",
        funding_reserve="0",
        order_latency_ms=100,
        cancel_latency_ms=30,
        stale_ms=3500,
        exit_slippage_bps="30",
        stop_distance_usd="0",
    )
    Config.initial(result)
    return result
