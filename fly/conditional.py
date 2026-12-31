"""One-shot, explicitly authorized paper entries. Watches never enter this path."""

from copy import deepcopy

from .model import check, integer
from .precision import decimal, quantize_perp_price


QUOTE_GRACE_MS = 1_500


def prepare(s, command, order, plan):
    trigger = command["trigger"]
    latency = s.config.order_latency_ms
    check(s.execution_version == 2 and s.config.strategy, "INVALID_ENTRY_TRIGGER")
    check("Trade" not in s.gaps and s.trade_ms >= 0
          and 0 <= s.now - s.trade_ms <= s.config.stale_ms, "TRADE_GAP")
    check(s.now + latency < command["valid_until_ms"], "EXPIRED")
    check(order.qty == decimal(command["qty"]), "SIZE_PRECISION")
    check(order.limit_px == decimal(command["limit_px"]), "PRICE_PRECISION")
    levels = [decimal(trigger["value"]), *map(decimal, trigger.get("then", []))]
    for level in levels:
        check(quantize_perp_price(level, s.config.sz_decimals, is_buy=True) == level,
              "INVALID_ENTRY_TRIGGER")
        check(not plan.triggered(level), "TRIGGER_INVALIDATED")
    check(order.side * (order.limit_px - levels[-1]) >= 0, "TRIGGER_LIMIT")
    above = trigger["operator"] == ">="
    check(s.book.bids[0][0] < levels[0] if above else s.book.asks[0][0] > levels[0],
          "TRIGGER_ALREADY_MET")
    # The reply deadline caps admission. Only this validated order can live
    # past it, until the separate, non-renewable trigger deadline.
    check(trigger["ttl_ms"] > latency, "INVALID_TRIGGER_WINDOW")
    order.valid_until_ms = integer(s.now + trigger["ttl_ms"])
    for target in plan.ladder or ([plan.tp] if plan.tp else []):
        integer(order.valid_until_ms + latency + target.get("rest_ttl_ms", 0) + s.config.cancel_latency_ms)
    order.trigger = deepcopy(trigger)


def _pending(s):
    if s and s.plan and s.plan.started_ms is None and not s.account.qty:
        return next((o for o in s.live() if o.trigger and o.status == "PENDING"), None)


def in_transit_until(s):
    """Next execution check, including a bounded wait for replacement depth."""
    o = _pending(s)
    if o is not None and o.triggered_ms is not None:
        return s.timers["ARRIVE/" + o.order_id][0]


def on_trade(r, px):
    s = r.s
    o = _pending(s)
    if not o or s.trade_ms <= o.created_ms:
        return
    if s.now - s.trade_ms > s.config.stale_ms:
        r.cancel(o, "DATA_GAP")
        return
    if s.plan.triggered(px):
        r.cancel(o, "TRIGGER_INVALIDATED")
        return
    if not o.awaiting_trigger:
        return
    if s.now + s.config.order_latency_ms >= o.valid_until_ms:
        r.cancel(o, "TRIGGER_EXPIRED")
        return
    path = o.trigger
    remaining = path.get("then", [])
    threshold = decimal(path["value"] if not o.trigger_step else remaining[o.trigger_step - 1])
    above = (path["operator"] == ">=") != bool(o.trigger_step % 2)
    if (px < threshold if above else px > threshold):
        return
    # One distinct, sequenced print per step. No interpolation between ticks.
    o.trigger_step += 1
    r.trigger_dirty = True
    r.record("ENTRY_TRIGGER_STEP", order_id=o.order_id, step=o.trigger_step,
             trade_ms=s.trade_ms, observed=px, threshold=threshold)
    if o.trigger_step > len(remaining):
        o.triggered_ms = s.now
        r.schedule("ARRIVE", o.order_id, s.now + s.config.order_latency_ms)
        r.record("ENTRY_TRIGGERED", order_id=o.order_id)


def on_book(r):
    s = r.s
    o = _pending(s)
    if o and o.triggered_ms is not None and s.book_ms > o.triggered_ms:
        due = o.triggered_ms + s.config.order_latency_ms
        if due <= s.now < min(o.valid_until_ms, due + QUOTE_GRACE_MS):
            # Let same-ms cancellations and invalidations win before matching.
            r.schedule("ARRIVE", o.order_id, s.now)


def ready(r, o):
    s = r.s
    check(o.triggered_ms is not None and s.plan and s.plan.plan_id == o.plan_id
          and not s.account.qty and "Trade" not in s.gaps, "AUTH_REVOKED")
    due = o.triggered_ms + s.config.order_latency_ms
    check(s.now >= due, "AUTH_REVOKED")
    deadline = min(o.valid_until_ms, due + QUOTE_GRACE_MS)
    check(s.now < deadline and "Book" not in s.gaps, "STALE_BOOK")
    if s.book is None or s.book_ms <= o.triggered_ms:
        # The print often consumes the previous quote. Never fill from it.
        r.schedule("ARRIVE", o.order_id, deadline)
        return False
    return True
