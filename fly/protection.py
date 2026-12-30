"""A correction reduces only the excess. An exit remains latched until flat."""

from decimal import ROUND_CEILING

from .matching import match_ioc
from .precision import ZERO, lot, quantize_perp_price


def protection_request(state):
    account, cfg = state.account, state.config
    if not account.qty or not state.fresh("Book"):
        return None
    side = -1 if account.qty > 0 else 1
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
    qty = abs(account.qty)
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
