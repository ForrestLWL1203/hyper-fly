"""Admission and fill checks for the versioned, model-priced protection plan."""

from dataclasses import replace

from .margin import maintenance
from .model import check
from .orders import stop_price
from .precision import ZERO, lot, positive
from .risk import assess
from .valuation import exit_estimate, stress_net


def tightened(s, plan, price):
    check(s.config.strategy, "LEGACY_PROTECTION")
    check(s.fresh("Mark"), "STALE_MARK")
    stop = stop_price(price, s.config)
    check(plan.side * (stop - plan.stop) > 0, "STOP_NOT_TIGHTER")
    check(plan.side * (s.mark - stop) > 0, "STOP_CROSSED")
    return replace(plan, stop=stop, protection_version=plan.protection_version + 1)


def classify(s, plan, orders):
    for o in orders:
        if not plan.counts_as_add(o) or o.opening or o.add_kind:
            continue
        # A fallback may reserve an adverse slot. It cannot label a
        # profitable primary order as adverse to bypass the rolling check.
        adverse = plan.side * (s.mark - s.account.entry_px) < 0 or (
            plan.side * (o.limit_px - s.account.entry_px) < 0
        )
        o.add_kind = "ADVERSE" if adverse else "ROLL"


def validate_profit(s, plan, active, new=(), minimum=None, *, quote=None, defer_quote=False, prior_stop=None):
    """Commit a floor only on a candidate plan. Rechecks use the approved floor."""
    orders = [*active, *new]
    roll = any(o.add_kind == "ROLL" for o in orders)
    if minimum is not None:
        check(any(o.add_kind == "ROLL" for o in new), "INVALID_MIN_PROFIT")
    if not roll and plan.profit_floor is None:
        return
    if roll and (new or not defer_quote):
        estimate = exit_estimate(s) if quote is None else quote
        for value in (estimate["round_net"], estimate["remaining_net"]):
            check(value is not None, "PROFIT_UNKNOWN")
            check(value > 0, "PROFIT_REQUIRED")
    after = stress_net(s, plan.stop, orders)
    check(after > 0, "PROFIT_FLOOR")
    required = plan.profit_floor or ZERO
    if any(o.add_kind == "ROLL" and not o.parent for o in new):
        # Compare with the old protection *before* applying the proposed change.
        required = max(required, stress_net(s, prior_stop if prior_stop is not None else s.plan.stop, active))
    if minimum is not None:
        required = max(required, positive(minimum, "INVALID_MIN_PROFIT"))
    check(after >= required, "PROFIT_DILUTION")
    if new and any(o.add_kind == "ROLL" for o in new):
        plan.profit_floor = after


def track_fill(s, o, qty, price):
    """Call immediately before applying the accounting fill."""
    plan, a = s.plan, s.account
    if o.reduce_only:
        if qty == abs(a.qty):
            plan.risk_lots.clear()
        else:
            remaining = abs(a.qty) - qty
            plan.risk_lots = {px: size * remaining / abs(a.qty) for px, size in plan.risk_lots.items()}
        return
    if o.opening:
        plan.opening_notional += qty * price
    if (
        plan.counts_as_add(o)
        and a.qty
        and (plan.side * (price - a.entry_px) < 0 or plan.side * (s.mark - a.entry_px) < 0)
    ):
        plan.adverse_intents.add(o.intent_id)
    plan.risk_lots[price] = plan.risk_lots.get(price, ZERO) + qty


def feasible_open(s, plan, o):
    """Largest safe lot for a single fresh OPEN. Never modify the request."""
    step = lot(s.config.sz_decimals)
    prices = [p for p, _ in o.routes(s.config)]
    hi = int(plan.start_equity * s.config.first_multiple / max(prices) / step)
    lo = 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = replace(o, qty=mid * step)
        if assess(s.account, s.config, plan, s.mark, [candidate]).approved:
            lo = mid
        else:
            hi = mid - 1
    return lo * step if lo * step * min(prices) >= s.config.min_notional else ZERO


def protection_gap(s):
    """Only actual inventory. Pending increases can be revoked independently."""
    plan = s.plan
    risk = assess(s.account, s.config, plan, s.mark, [])
    # For emergency execution, test the actual inventory, including its
    # profitable lots. Conservative admission alone cannot force an exit.
    cfg = s.config
    px = plan.stop * (1 - plan.side * cfg.stress_bps / 10000)
    value = abs(s.account.qty) * px
    if s.account.equity(px) - value * cfg.taker_rate <= maintenance(value, cfg.tiers):
        return "STOP_MARGIN"
    if risk.used > plan.target:
        return "RISK_BUDGET"
    if len(plan.adverse_intents) > s.config.adverse_limit or (plan.adverse_intents and not plan.adverse):
        return "ADVERSE_LIMIT"
    if plan.profit_floor is not None and stress_net(s, plan.stop) < plan.profit_floor:
        return "PROFIT_DILUTION"
    return ""
