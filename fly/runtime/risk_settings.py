"""Bind operator edits to a single active paper style at a round boundary."""

from decimal import localcontext

from fly.model import RISK_PROFILE_FIELDS, STRATEGY_FIELDS, check, keys
from fly.precision import CONTEXT, decimal
from fly.strategies import payload


def risk_preset(strategy, values):
    """Validate decimal strings with the same rules used to create a new preset."""
    keys(values, "first_multiple exposure_multiple risk_fraction")
    check(all(isinstance(v, str) for v in values.values()), "INVALID_RISK_PROFILE")
    with localcontext(CONTEXT):
        initial = payload(strategy, **values)
    return {k: initial[k] for k in STRATEGY_FIELDS}


def risk_change(config, profiles):
    """Generate one replayable change, never a new Init or a style switch."""
    if not config.strategy or config.strategy not in profiles:
        return None
    preset = risk_preset(config.strategy, profiles[config.strategy])
    profile = {key: preset[key] for key in RISK_PROFILE_FIELDS}
    changed = config.with_risk_profile(profile)
    if (
        config.first_multiple == changed.first_multiple
        and config.exposure_target == changed.exposure_target
        and config.exposure_hard == changed.exposure_hard
        and decimal(config.risk_target["value"]) == decimal(changed.risk_target["value"])
    ):
        return None
    return {"risk_profile": profile}
