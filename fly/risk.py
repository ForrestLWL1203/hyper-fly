"""Pure admission tests. No price signal, execution or strategy."""

from dataclasses import dataclass
from decimal import Decimal

from .margin import maintenance, max_leverage
from .precision import ZERO


@dataclass(frozen=True)
class Assessment:
    reason: str
    qty: Decimal
    used: Decimal
    target: Decimal
    buffer: Decimal
    notional: Decimal
    equity: Decimal
    margin: Decimal
    reserved: Decimal
    scenario_mark: Decimal

    @property
    def approved(self):
        return self.reason in ("OK", "APPROVED_IN_BUFFER")

    def detail(self):
        return dict(
            vars(self),
            approved=self.approved,
            buffer_used=min(self.buffer, max(ZERO, self.used - self.target)),
            headroom=self.target + self.buffer - self.used,
        )


def budget_reason(used, target, buffer):
    if used <= target:
        return "OK"
    if used <= target + buffer:
        return "APPROVED_IN_BUFFER"
    return "RISK_BUDGET"


def closes_at_loss(account, plan, fills, fee_rate):
    """Legacy execution v1 only. Evaluate a full reduction before consuming depth.

    Only open inventory and its unallocated entry fees matter. Previously
    realized PnL, funding and AI costs do not change this position's exit rule.
    """
    remaining = abs(account.qty)
    turnover = ZERO
    for price, size in fills:
        taken = min(size, remaining)
        turnover += price * taken
        remaining -= taken
        if not remaining:
            break
    if not account.qty or remaining:
        return False
    net = plan.side * (turnover - account.cost) - plan.entry_fees_left - turnover * fee_rate
    return net < 0


def assess(account, cfg, plan, mark, orders, *, ioc_best: tuple[str, Decimal] | None = None):
    """Recalculate from the actual position plus distinct, executable remainders.

    Independent orders contribute additively. For the same remainder the limit
    and authorized IOC are alternative execution paths. Profitable virtual entries
    may not finance an adverse subset of the pending orders.
    """
    increases = [o for o in orders if o.active and not o.reduce_only]
    existing = abs(account.qty)
    side = plan.side
    leverage = plan.margin_leverage(cfg)
    stop = plan.stop * (1 - side * cfg.stress_bps / 10000)
    opening = plan.opening_notional
    adverse = set(plan.adverse_intents)
    downside = max(ZERO, side * (account.cost - existing * stop))
    if cfg.strategy and plan.risk_lots:
        # A profitable earlier lot must not fund the downside of a later one.
        downside = sum(max(ZERO, side * (px - stop)) * size for px, size in plan.risk_lots.items())
    used = (
        plan.losses
        + plan.paid
        + plan.funding_paid
        + cfg.funding_reserve
        + downside
        + existing * stop * cfg.taker_rate
    )
    qty, added, reason = existing, plan.added, ""
    scenarios = {mark}
    if plan.triggered(mark) or plan.exit_reason:
        reason = "PLAN_INVALID"
    reference = account.entry_px if existing else None
    pricing = []
    for o in increases:
        r = o.remaining
        paths = list(o.routes(cfg))
        # The limit bounds the cost but not adverse averaging. The best
        # executable price and the limit bound every fill in this sweep.
        if ioc_best is not None and o.order_id == ioc_best[0]:
            paths.append((ioc_best[1], cfg.taker_rate))
        pricing.append((o, paths))
        scenarios.update(p for p, _ in paths)
        qty += r
        used += (
            r * max(max(ZERO, side * (p - stop)) + p * max(ZERO, rate) for p, rate in paths)
            + r * stop * cfg.taker_rate
        )
        if cfg.strategy and o.opening:
            opening += r * max(p for p, _ in paths)
        if plan.counts_as_add(o):
            added += r
            if cfg.strategy and reference:
                against = side * (mark - reference) < 0 or any(
                    side * (p - reference) < 0 for p, _ in paths
                )
                if against or o.add_kind == "ADVERSE":
                    adverse.add(o.intent_id)
                primary_against = side * (mark - reference) < 0 or side * (o.limit_px - reference) < 0
                if ioc_best is not None and o.order_id == ioc_best[0]:
                    primary_against |= side * (ioc_best[1] - reference) < 0
                if o.add_kind and (o.add_kind == "ADVERSE") != primary_against:
                    reason = reason or "ADD_PATH_CHANGED"
            if not reference or (
                not plan.adverse
                and (side * (mark - reference) < 0 or any(side * (p - reference) < 0 for p, _ in paths))
            ):
                reason = reason or "ADD_NOT_ALLOWED"
        if any(plan.triggered(p) for p, _ in paths):
            reason = reason or "PLAN_INVALID"
    if cfg.strategy:
        if opening > plan.start_equity * cfg.first_multiple:
            reason = reason or "FIRST_LIMIT"
        if len(adverse) > cfg.adverse_limit:
            reason = reason or "ADVERSE_LIMIT"
        # Current cash already includes all booked fees and funding. Ignore
        # hoped-for gains on pending entries when testing maintenance at exit.
        cash_at_stop = account.cash - (used - plan.losses - plan.paid - plan.funding_paid)
        if cash_at_stop <= maintenance(qty * stop, cfg.tiers):
            reason = reason or "STOP_MARGIN"
    if not plan.dynamic_add and added > plan.max_added:
        reason = reason or "ADD_LIMIT"
    # The mark and the two outside entry prices bound all intermediate
    # scenarios. The margin shortfall is convex between these endpoints.
    # Keep current-mark reserves separate from a projected failure.
    for price in dict.fromkeys((mark, min(scenarios), max(scenarios))):
        entry_costs = sum(
            (
                o.remaining
                * max(p * max(rate, ZERO) + max(ZERO, side * (p - price)) for p, rate in paths)
                for o, paths in pricing
            ),
            ZERO,
        )
        value = account.equity(price) - entry_costs
        nominal = qty * price
        required = nominal / leverage
        if price == mark:
            reserve = (qty - existing) * mark / leverage + entry_costs
            scenario_mark, notional, equity, margin = mark, nominal, value, required
        if value <= 0 or nominal > cfg.exposure_target * value:
            reason = reason or "EXPOSURE_LIMIT"
        elif leverage > max_leverage(nominal, cfg.tiers):
            reason = reason or ("LEVERAGE_LIMIT" if plan.leverage is not None else "MARGIN_SHORTFALL")
        elif required > value or value <= maintenance(nominal, cfg.tiers):
            reason = reason or "MARGIN_SHORTFALL"
        if reason:
            scenario_mark, notional, equity, margin = price, nominal, value, required
            break
    return Assessment(
        reason or budget_reason(used, plan.target, plan.buffer),
        qty,
        used,
        plan.target,
        plan.buffer,
        notional,
        equity,
        margin,
        reserve,
        scenario_mark,
    )


def exposure_band(account, cfg, mark):
    equity = account.equity(mark)
    nominal = abs(account.qty) * mark
    if account.qty and (equity <= 0 or equity < maintenance(nominal, cfg.tiers)):
        return "LIQUIDATION"
    if nominal > cfg.exposure_hard * equity:
        return "HARD"
    if nominal > cfg.exposure_target * equity:
        return "BUFFER"
    return "NORMAL"
