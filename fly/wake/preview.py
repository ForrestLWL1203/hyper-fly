"""Read-only cost of crossing visible depth for a resting remainder."""

from decimal import localcontext

from fly.matching import match_ioc
from fly.precision import CONTEXT, ZERO
from fly.state import State


def chase_preview(state: State, order_id: str) -> dict | None:
    """Compare equal quantities at the resting limit and current opposite quotes.

    Positive differences are adverse. This hypothetical sweep grants no price
    or execution authority, including for an existing expiry instruction.
    """
    order = state.orders.get(order_id)
    if (
        not order
        or not order.can_rest
        or order.status not in ("RESTING", "PARTIAL")
        or order.reason == "QUEUE_PAUSED"
        or (not order.position_bound and order.accepted_ms + order.ttl <= state.now)
        or not state.plan
        or state.plan.plan_id != order.plan_id
        or state.plan.exit_reason
        or not (state.mode == "RUNNING" or (state.manage_paused and order.reduce_only))
        or state.frozen
        or state.receipts
        or not state.fresh("Book")
        or not state.fresh("Mark")
        or "Trade" in state.gaps
    ):
        return None

    with localcontext(CONTEXT):
        live = state.live()
        if any(o.parent == order_id for o in live):
            return None
        qty = order.remaining
        if order.reduce_only:
            # Release only this order's reservation, even during another cancel.
            reserved = sum((o.remaining for o in live if o is not order and o.reduce_only), ZERO)
            qty = min(qty, -order.side * state.account.qty - reserved)
        if qty <= 0:
            return None
        levels = state.book.asks if order.side > 0 else state.book.bids
        fills = match_ioc(state.book, order.side, qty, levels[-1][0], consume=False)
        done = sum((size for _, size in fills), ZERO)
        turnover = sum((px * size for px, size in fills), ZERO)
        reference = order.limit_px * done
        adverse = turnover - reference if order.side > 0 else reference - turnover
        fee = turnover * state.config.taker_rate
        return dict(
            fillable_btc=format(done, "f"),
            shortfall_btc=format(qty - done, "f"),
            avg_px=format(turnover / done, ".6f") if done else None,
            adverse_bps=format(adverse * 10000 / reference, ".6f") if done else None,
            adverse_usd=format(adverse, "f"),
            taker_fee_usd=format(fee, "f"),
            extra_fee_usd=format(fee - reference * state.config.maker_rate, "f"),
        )
