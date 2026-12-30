"""Offline BTC matching.

Adapted from Hyper-Echo f0fb9c37 execution/mirror/venue.py:331-346,
Venue.paper_fill. Preserve price priority and the limit, expose every fill
and share consumed depth. The caller owns book identity, freshness and fees.
"""

from dataclasses import dataclass
from decimal import Decimal, localcontext

from .model import check, identifier
from .precision import CONTEXT, ZERO, positive


@dataclass
class Book:
    book_id: str
    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]


def _levels(rows, descending):
    check(isinstance(rows, list) and rows, "EMPTY_BOOK")
    levels = []
    seen = set()
    for row in rows:
        check(isinstance(row, (tuple, list)) and len(row) == 2, "INVALID_LEVEL")
        px = positive(row[0], "INVALID_BOOK_PRICE")
        qty = positive(row[1], "INVALID_BOOK_SIZE")
        check(px not in seen, "DUPLICATE_LEVEL")
        seen.add(px)
        levels.append((px, qty))
    return sorted(levels, reverse=descending)


def make_book(book_id, bids, asks):
    identifier(book_id)
    book = Book(book_id, _levels(bids, True), _levels(asks, False))
    check(book.bids[0][0] < book.asks[0][0], "CROSSED_BOOK")
    return book


def _validate_side(side):
    check(type(side) is int and side in (1, -1), "INVALID_SIDE")


def match_ioc(book: Book, side: int, qty: Decimal, limit_px: Decimal, *, consume=True):
    """Return (price, quantity) per level. A preview leaves the snapshot intact."""
    _validate_side(side)
    remaining = positive(qty)
    limit_px = positive(limit_px)
    levels = book.asks if side > 0 else book.bids
    fills = []
    with localcontext(CONTEXT):
        for index, (px, depth) in enumerate(levels):
            if (px - limit_px) * side > 0:
                break
            if not depth:
                continue
            size = min(remaining, depth)
            fills.append((px, size))
            if consume:
                # Keep each original level index and the observed price range.
                levels[index] = (px, depth - size)
            remaining -= size
            if not remaining:
                break
    return fills


def _queue_key(order):
    # One FIFO for prices such as "100" and "100.0", including after replay.
    text = format(order.limit_px, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{order.side}:{text}"


def _visible_depth(book, side, px):
    levels = book.bids if side > 0 else book.asks
    if (px - levels[-1][0]) * side < 0:
        return None
    return next((size for price, size in levels if px == price), ZERO)


def _initialize_visible(slots, book, observed_ms):
    """Assign only the unaccounted public quantity, once per newly visible group."""
    first = slots[0]
    depth = _visible_depth(book, first["side"], first["px"])
    if depth is None:
        return
    # Cancellations cannot prove which external lots went away. They never
    # move an existing order forward, but new lots can stand between ours.
    queued = sum((s["ahead_qty"] for s in slots if not s.get("uncertain")), ZERO)
    extra = max(ZERO, depth - queued)
    for slot in slots:
        if slot["ready_ms"] is None and not slot.get("uncertain"):
            slot["ahead_qty"] += extra
            extra = ZERO
            slot["ready_ms"] = observed_ms


def post_alo(queues, book: Book, order):
    return post_resting(queues, book, order, post_only=True)


def post_resting(queues, book: Book, order, *, post_only=False):
    """Queue an ALO or a GTC remainder even if its sweep exhausted the opposite side."""
    _validate_side(order.side)
    price = positive(order.limit_px)
    positive(order.remaining)
    if post_only:
        bid = next((p for p, q in book.bids if q), None)
        ask = next((p for p, q in book.asks if q), None)
        check(bid and ask, "BOOK_UNAVAILABLE")
        check(price < ask if order.side > 0 else price > bid, "POST_ONLY_WOULD_TAKE")
    slots = queues.setdefault(_queue_key(order), [])
    check(not slots or slots[-1]["accepted_seq"] < order.accepted_seq, "QUEUE_ORDER_CONFLICT")
    slot = dict(
        order_id=order.order_id,
        side=order.side,
        px=price,
        accepted_seq=order.accepted_seq,
        ahead_qty=ZERO,
        ready_ms=None,
    )
    slots.append(slot)
    with localcontext(CONTEXT):
        _initialize_visible(slots, book, order.accepted_ms)
    return "QUEUE_UNKNOWN" if slot["ready_ms"] is None else None


def refresh_queues(queues, book: Book, *, observed_ms=0):
    """Establish previously unknown queue positions without backfilling prints."""
    with localcontext(CONTEXT):
        for slots in queues.values():
            if slots[-1]["ready_ms"] is None:
                _initialize_visible(slots, book, observed_ms)


def remove_order(queues, order):
    """Cancellation removes our slot but never cancels external quantity."""
    key = _queue_key(order)
    slots = queues.get(key, [])
    for i, slot in enumerate(slots):
        if slot["order_id"] == order.order_id:
            slots.pop(i)
            if i < len(slots) and not slot.get("uncertain"):
                with localcontext(CONTEXT):
                    slots[i]["ahead_qty"] += slot["ahead_qty"]
            if not slots:
                del queues[key]
            return


def match_trade(queues, orders, side: int, px: Decimal, qty: Decimal, trade_ms: int):
    """Allocate one deduplicated, ordered aggressor print to the opposing FIFO.

    Advance public queues only. The engine applies returned maker quantities
    at each order's own limit and removes terminal orders before the next print.
    """
    _validate_side(side)
    px = positive(px)
    remaining = positive(qty)
    opposing = (slots for slots in queues.values() if slots[0]["side"] == -side)
    levels = sorted(opposing, key=lambda slots: slots[0]["px"], reverse=side < 0)
    fills = []
    with localcontext(CONTEXT):
        for slots in levels:
            limit = slots[0]["px"]
            if (px - limit) * side < 0:
                break
            through = px != limit
            for slot in slots:
                order = orders[slot["order_id"]]
                # Do not bypass an uncertain queue to fill worse prices.
                if (
                    slot.get("uncertain")
                    or slot["ready_ms"] is None
                    or trade_ms <= max(order.accepted_ms, slot["ready_ms"])
                ):
                    return fills
                if through:
                    slot["ahead_qty"] = ZERO
                else:
                    used = min(remaining, slot["ahead_qty"])
                    slot["ahead_qty"] -= used
                    remaining -= used
                size = min(remaining, order.remaining)
                if size:
                    evidence = "through_trade_estimate" if through else "same_price"
                    fills.append((order.order_id, size, evidence))
                    remaining -= size
                if not remaining:
                    return fills
    return fills
