"""Read-only IOC previews. Only an explicit model limit can authorize a price."""

from decimal import localcontext

from fly.matching import match_ioc
from fly.precision import CONTEXT, ZERO, quantize_perp_price
from fly.wake.scheduler import idle_account
from .ledger import _ENTRY_PRICE_ROOM, _first_size, _n
from .market import _latest_bar, _number
from .protocol import aligned


def _atr_room(hl, now):
    # Use only a small fraction of a completed range. No ATR means no extra ticks.
    windows = hl.get("candles", {}).get("windows", {})
    amounts = []
    for period, divisor in (("5m", 10), ("15m", 20)):
        if _latest_bar(windows, period, now):
            atr = _number(windows[period].get("atr14"))
            if atr is not None and atr >= ZERO:
                amounts.append(atr / divisor)
    return min(amounts, default=ZERO)


def entry_quote_hint(state, market) -> str | None:
    """Preview the same size as first_size_hint against unconsumed paper depth."""
    if state.frozen or not idle_account(state) or not aligned(state, market):
        return None
    if market["execution"].get("awaiting_new_book"):
        return None
    cfg = state.config
    with localcontext(CONTEXT):
        ask, buy_qty = _first_size(state, state.book.asks)
        bid, sell_qty = _first_size(state, state.book.bids)
        if ask is None or bid is None or ask <= bid:
            return None
        spread = ask - bid
        room = _atr_room(market["venues"]["hl"], state.now)
        cap = min(_ENTRY_PRICE_ROOM, cfg.stress_bps / 10000)
        quotes = []
        widened = False
        for label, side, px, qty in (("多买≤", 1, ask, buy_qty), ("空卖≥", -1, bid, sell_qty)):
            if qty * px < cfg.min_notional:
                continue
            # The spread consumes the buffer. Round inward, never across the cap.
            extra = max(ZERO, min(room, px * cap) - spread)
            limit = quantize_perp_price(px + side * extra, cfg.sz_decimals, is_buy=side > 0)
            fills = match_ioc(state.book, side, qty, limit, consume=False)
            if not fills:
                continue
            widened |= limit != px
            size = sum((amount for _, amount in fills), ZERO)
            quotes.append(f"{label}{_n(limit)} 可成{_n(size)}BTC至{_n(fills[-1][0])}")
        if not quotes:
            return None
        basis = "ATR与滑点封顶扣点差" if widened else "仅对手价"
        return f"即时IOC试算(首仓参考量内，{basis}，非授权) " + " ".join(quotes)
