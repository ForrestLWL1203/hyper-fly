"""Read-only, fill-based PnL for the active BTC round (USD).

The executable quote, stressed exit and conservative risk charge intentionally
answer different questions. In particular, none of these functions modifies
the book, grants a risk allowance or assumes that resting take profits fill.
"""

from decimal import Decimal, localcontext

from .matching import match_ioc
from .precision import CONTEXT, ZERO, quantize_perp_price


def _bookings(state):
    """Return current-round bookings and the funding still carried by inventory.

    Allocate settled funding like entry fees, pro rata on *subsequent*
    reductions. A late report therefore uses the settlement boundary, not
    the quantity when it arrived. Match Engine.fund's same-ms taker ordering.
    """
    plan = state.plan
    if not plan:
        return ZERO, ZERO, ZERO, ZERO
    pid = plan.plan_id
    payments = sorted(
        (row for row in state.funding if row["plan_id"] == pid and row["amount"]),
        key=lambda row: row["settlement_ms"],
    )
    funding = sum((row["amount"] for row in payments), ZERO)
    start = len(state.fills)
    while start and state.fills[start - 1]["plan_id"] == pid:
        start -= 1
    held = abs(state.seed_qty) if pid == state.seed_plan else ZERO
    fees = realized = carried = ZERO
    index = 0
    for i in range(start, len(state.fills)):
        fill = state.fills[i]
        fees += fill["fee"]
        realized += fill["realized"]
        while index < len(payments):
            payment = payments[index]
            at = payment["settlement_ms"]
            if at > fill["time_ms"]:
                break
            if at == fill["time_ms"]:
                # A punctual report can precede later maker prints in the same
                # input batch. A late one already includes all such prints.
                before_taker = state.execution_version == 2 and fill["role"] == "taker"
                punctual = not payment.get("late") and abs(payment["qty"]) == held
                if not before_taker and not punctual:
                    break
            carried += payment["amount"]
            index += 1
        change = plan.side * fill["side"] * fill["qty"]
        if change < 0 and held:
            carried = carried * (held + change) / held
        held += change
    carried += sum((row["amount"] for row in payments[index:]), ZERO)
    return realized - fees + funding, fees, funding, carried


def _quote(state):
    """Re-use the paper matcher including consumed depth and price priority."""
    a, book = state.account, state.book
    if not a.qty or not state.fresh("Book"):
        return ZERO, None, None, None
    side = 1 if a.qty > 0 else -1
    levels = book.bids if side > 0 else book.asks
    fills = match_ioc(book, -side, abs(a.qty), levels[-1][0], consume=False)
    qty = sum((size for _, size in fills), ZERO)
    total = sum((price * size for price, size in fills), ZERO)
    fee = total * state.config.taker_rate
    # Never extrapolate the last visible price over an unobserved remainder.
    proceeds = side * (total - a.cost) - fee if qty == abs(a.qty) else None
    return qty, total / qty if qty else None, fee, proceeds


def quote_net(state, booked: Decimal) -> Decimal | None:
    """Hot-path peak sample. The caller already tracks booked PnL incrementally."""
    with localcontext(CONTEXT):
        proceeds = _quote(state)[3]
        return None if proceeds is None else booked + proceeds


def exit_estimate(state) -> dict:
    """Estimate immediate taker exit at remaining visible levels, without consuming them."""
    with localcontext(CONTEXT):
        booked, fees, funding, carried = _bookings(state)
        qty, avg_px, fee, proceeds = _quote(state)
        round_net = remaining_net = None
        if proceeds is not None and state.plan:
            round_net = booked + proceeds
            remaining_net = proceeds - state.plan.entry_fees_left + carried
        return dict(
            round_net=round_net,
            remaining_net=remaining_net,
            filled_qty=qty,
            avg_px=avg_px,
            fee=fee,
            booked=booked,
            fees=fees,
            funding=funding,
            remaining_funding=carried,
            closed_net=state.account.cash - state.account.initial_cash - booked,
        )


def protection_estimate(state, *, booked=None):
    """Whole round at the current stop, ignoring unfilled targets and increases.

    A fill at break_even pays the exit fee. A trigger at stress_break_even
    must also absorb the configured slippage and any reserved funding.
    Round each trigger toward profit, in the same price grid as a real stop.
    """
    with localcontext(CONTEXT):
        plan, a, cfg = state.plan, state.account, state.config
        if not plan or not a.qty:
            return None
        if booked is None:
            booked = _bookings(state)[0]
        side = plan.side
        slope = abs(a.qty) * (side - cfg.taker_rate)
        base = booked - side * a.cost
        factor = 1 - side * cfg.stress_bps / 10000

        def threshold(coefficient, reserve):
            if side * coefficient <= 0:
                return None
            price = (reserve - base) / coefficient
            if price <= 0 or price.adjusted() > 18:
                return None
            # On shorts a sub-tick buyback cannot be rounded down to a valid stop.
            if side < 0 and price < Decimal(1).scaleb(cfg.sz_decimals - 6):
                return None
            return quantize_perp_price(price, cfg.sz_decimals, is_buy=side < 0)

        return dict(break_even=threshold(slope, ZERO),
                    stress_break_even=threshold(slope * factor, cfg.funding_reserve),
                    stop_net=base + slope * plan.stop,
                    stress_net=stress_net(state, plan.stop))


def stress_net(state, stop: Decimal, orders=(), *, all_filled=False) -> Decimal:
    """Net if protection executes beyond the mark trigger by stress_bps.

    For each independent increase use its worst route, including an authorized
    fallback only once. Approval also considers non-fill when more adverse.
    `all_filled` is for displaying the separate hypothetical full-fill result.
    """
    with localcontext(CONTEXT):
        cfg, plan, a = state.config, state.plan, state.account
        increases = [o for o in orders if o.active and not o.reduce_only and o.remaining > 0]
        booked = plan.settled_net if plan and plan.settled_net is not None else _bookings(state)[0]
        if not a.qty and not increases:
            return booked
        side = plan.side if plan else increases[0].side
        px = stop * (1 - side * cfg.stress_bps / 10000)
        exit_fee = px * cfg.taker_rate
        result = booked + side * (abs(a.qty) * px - a.cost) - abs(a.qty) * exit_fee
        for order in increases:
            worst = min(
                side * (px - price) - price * max(rate, ZERO) - exit_fee
                for price, rate in order.routes(cfg)
            )
            result += order.remaining * (worst if all_filled else min(ZERO, worst))
        return result - cfg.funding_reserve
