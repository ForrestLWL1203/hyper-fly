"""A correction reduces only the excess. An exit remains latched until flat."""

from decimal import ROUND_CEILING

from .execution_plan import pending_reduction
from .matching import match_ioc
from .precision import ZERO, decimal, lot, quantize_perp_price


def trim_ready(state):
    # Unlike a mandatory exit, this reduction cannot rely on an unresolved
    # receipt. An already approved market exit gets to use the depth first.
    return bool(
        state.plan and state.plan.trim_pending and not state.plan.exit_reason
        and state.band != "HARD" and state.fresh("Mark") and state.fresh("Book")
        and not state.frozen and not state.receipts
        and not any(pending_reduction(o) for o in state.live())
    )


def exit_price(state):
    """Bound one reduction against the original best on this fresh paper book."""
    cfg = state.config
    if not state.account.qty or not state.fresh("Book"):
        return None
    side = -1 if state.account.qty > 0 else 1
    levels = state.book.asks if side > 0 else state.book.bids
    best = next((p for p, q in levels if q), None)
    if best is None:
        return None
    # match_ioc retains depleted levels. In v2 the original best stays the
    # slippage reference for every attempt on this snapshot.
    reference = levels[0][0] if state.execution_version == 2 else best
    px = quantize_perp_price(
        reference * (1 + side * cfg.exit_slippage_bps / 10000), cfg.sz_decimals, is_buy=side > 0
    )
    if state.execution_version == 2 and side * (best - px) > 0:
        return None
    return px


def protection_request(state, *, trim=False):
    px = exit_price(state)
    if px is None:
        return None
    account, cfg = state.account, state.config
    side = -1 if account.qty > 0 else 1
    qty = abs(account.qty)
    if trim:
        if not trim_ready(state):
            return None
        requested = decimal(state.plan.trim["qty"])
        return (requested, px) if ZERO < requested < qty else None
    if state.plan.exit_reason:
        return qty, px
    # Each unit sold (bought back for shorts) reduces marked notional by M.
    # Equity changes by actual price improvement minus taker fees.
    if state.band != "HARD" or not state.fresh("Mark"):
        return None
    mark, cap = state.mark, cfg.exposure_hard
    gap = qty * mark - cap * account.equity(mark)
    total = ZERO
    step = lot(cfg.sz_decimals)
    for price, available in match_ioc(state.book, side, qty, px, consume=False):
        improvement = mark + cap * (side * (mark - price) - price * cfg.taker_rate)
        if improvement <= 0:
            break
        needed = (gap / improvement).quantize(step, rounding=ROUND_CEILING)
        total += min(needed, available)
        if available >= needed:
            break
        gap -= available * improvement
    return (total, px) if total else None
