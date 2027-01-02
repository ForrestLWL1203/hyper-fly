"""Read-only IOC previews and bounded price resolution on a frozen paper cut."""

from decimal import localcontext

from fly.matching import match_ioc
from fly.precision import CONTEXT, ZERO, decimal, quantize_perp_price
from fly.wake.scheduler import idle_account
from .field_issue import FieldError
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


def _room(px, needed):
    cap = px * 5 / 10000
    return cap if needed is None else min(cap, max(px * 2 / 10000, needed))


def _retest(path, method, side, needed, limit, digits):
    """Soften only an approach to support/resistance, never the breakout or return."""
    if not path or "zone" in path:
        return
    levels = [decimal(path["value"]), *map(decimal, path.get("then", []))]
    # A buy retest approaches from above, a sell retest from below.
    index = 0 if path["operator"] == ("<=" if side > 0 else ">=") else 1
    if index >= len(levels) or (index == 0 and ("close_tf" in path or method == "BREAKOUT")):
        return
    px = levels[index]
    room = _room(px, needed)
    for adjacent in (index - 1, index + 1):
        if 0 <= adjacent < len(levels):
            room = min(room, abs(levels[adjacent] - px) / 2)
    if index == len(levels) - 1:
        # Entry slippage and the terminal retest share one cap. Never stack them.
        room = min(room, max(ZERO, side * (limit - px)))
    adjusted = quantize_perp_price(px + side * room, digits, is_buy=side > 0)
    if adjusted == px:
        return
    if index == 0:
        path["value"] = format(adjusted.normalize(), "f")
    else:
        path["then"][0] = format(adjusted.normalize(), "f")
    return dict(step=index + 1, requested=format(px, "f"), effective=format(adjusted.normalize(), "f"))


def lock_entry_prices(state, market, p, qty, *, retest):
    """Resolve AUTO once. Only concrete ticks go to the quote, journal and matcher."""
    side = 1 if p["direction"] == "LONG" else -1
    book = state.book
    if not book or not aligned(state, market) or market["execution"].get("awaiting_new_book"):
        raise FieldError("STALE_EXECUTION", "invalid", "limit_px")
    ask, bid = (next((px for px, size in levels if size > ZERO), None)
                for levels in (book.asks, book.bids))
    if not ask or not bid or ask <= bid:
        raise FieldError("BOOK_UNAVAILABLE", "invalid", "limit_px")
    best = ask if side > 0 else bid
    levels = book.asks if side > 0 else book.bids
    fills = match_ioc(book, side, qty, levels[-1][0], consume=False)
    impact = abs(fills[-1][0] - best)
    thin = sum((size for _, size in fills), ZERO) < qty
    atr = _atr_room(market["venues"]["hl"], state.now)
    needed = None if thin else max(atr, ask - bid + impact)
    path = p.get("trigger")
    base = best
    if path:
        if "zone" in path:
            base = decimal(path["zone"][-1 if side > 0 else 0])
        else:
            base = decimal(path["then"][-1] if "then" in path else path["value"])
    auto = p["limit_px"] == "AUTO"
    digits = state.config.sz_decimals
    room = _room(base, needed)
    if auto:
        bound = quantize_perp_price(base + side * room, digits, is_buy=side > 0)
        p["limit_px"] = format(bound.normalize(), "f")
    audit = dict(auto_limit=auto, reference_px=format(base, "f"), limit_px=p["limit_px"],
                 bps=_n(room * 10000 / base), spread=format(ask - bid, "f"), atr_room=format(atr, "f"),
                 impact=format(impact, "f"), thin=thin)
    if retest:
        audit["retest"] = _retest(path, p["method"], side, needed, decimal(p["limit_px"]), digits)
    return audit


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
