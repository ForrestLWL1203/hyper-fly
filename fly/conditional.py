"""One-shot, explicitly authorized paper entries. Watches never enter this path."""

from copy import deepcopy

from .market.candles import WINDOW_MS
from .model import check, integer, validate_entry_trigger
from .precision import decimal, quantize_perp_price


QUOTE_GRACE_MS = 1_500


def admission_mode(trigger):
    """One fresh price can prove at most one step, never a close or flow."""
    if "close_tf" in trigger:
        return "NEXT_CLOSE"
    return "LAST_TRADE"


def prepare(s, command, order, plan, *, at_admission=False):
    trigger = command["trigger"]
    if "close_tf" in trigger:
        # Standalone cost projections can call prepare without the planner.
        validate_entry_trigger(trigger, mandate=True)
    latency = s.config.order_latency_ms
    check(s.execution_version == 2 and s.config.strategy, "INVALID_ENTRY_TRIGGER")
    check("Trade" not in s.gaps and s.trade_ms >= 0
          and 0 <= s.now - s.trade_ms <= s.config.stale_ms, "TRADE_GAP")
    check(s.now + latency < command["valid_until_ms"], "EXPIRED")
    check(order.qty == decimal(command["qty"]), "SIZE_PRECISION")
    check(order.limit_px == decimal(command["limit_px"]), "PRICE_PRECISION")
    zone = trigger.get("zone")
    levels = list(map(decimal, zone or [trigger["value"], *trigger.get("then", [])]))
    for level in levels:
        check(quantize_perp_price(level, s.config.sz_decimals, is_buy=True) == level,
              "INVALID_ENTRY_TRIGGER")
        check(not plan.triggered(level), "TRIGGER_INVALIDATED")
    worst = levels[0] if zone and order.side < 0 else levels[-1]
    check(order.side * (order.limit_px - worst) >= 0, "TRIGGER_LIMIT")
    if not zone and not at_admission:
        above = trigger["operator"] == ">="
        check(s.book.bids[0][0] < levels[0] if above else s.book.asks[0][0] > levels[0],
              "TRIGGER_ALREADY_MET")
    # The reply deadline caps admission. Only this validated order can live
    # past it, until the separate, non-renewable trigger deadline.
    check(trigger["ttl_ms"] > latency, "INVALID_TRIGGER_WINDOW")
    order.valid_until_ms = integer(s.now + trigger["ttl_ms"])
    if "close_tf" in trigger:
        width = WINDOW_MS[trigger["close_tf"]]
        check((s.now // width + 1) * width + latency < order.valid_until_ms, "INVALID_TRIGGER_WINDOW")
    for target in plan.ladder or ([plan.tp] if plan.tp else []):
        integer(order.valid_until_ms + latency + target.get("rest_ttl_ms", 0) + s.config.cancel_latency_ms)
    order.trigger = deepcopy(trigger)


def immediate_entry(s, o):
    """Single protected open. Existing GTC mandates keep their original arrival rules."""
    return (
        s.execution_version == 2 and s.config.strategy and s.plan and s.plan.position_policy >= 7
        and s.plan.started_ms is None and not s.account.qty and s.plan.plan_id == o.plan_id
        and o.status == "PENDING" and not o.filled and o.action == "OPEN" and o.opening
        and not o.trigger and o.complete_entry
        and o.origin == "AI" and o.order_id == o.command_id
        and (o.execution == "IOC" or (o.execution == "GTC" and s.plan.mandate
             and s.plan.mandate["conditions"]["entry"].get("gtc_book_wait") is True))
    )


def wait_for_consumed_book(r, o):
    """A print invalidated the quote in transit. Never use that depth again."""
    s = r.s
    if (s.book is not None or s.gaps or not immediate_entry(s, o)
            or s.plan.position_policy < 9 or not s.fresh("Mark")
            or s.mode != "RUNNING" or s.frozen or s.receipts or s.plan.exit_reason
            or o.execution_revision != s.config_version
            or not 0 <= s.book_ms <= s.trade_ms <= s.now
            or s.now - s.book_ms > s.config.stale_ms):
        return False
    due = o.created_ms + s.config.order_latency_ms
    deadline = min(o.valid_until_ms, due + QUOTE_GRACE_MS)
    if not due <= s.now < deadline:
        return False
    # A book and another consuming print may arrive together. They cannot
    # extend the original deadline or generate another authorization.
    r.schedule("ARRIVE", o.order_id, deadline)
    if s.now == due:
        r.record("ENTRY_QUOTE_WAIT", order_id=o.order_id, book_ms=s.book_ms,
                 reason="CONSUMED_BOOK", limit_px=o.limit_px, until_ms=deadline)
    return True


def wait_for_quote(r, o):
    """Bound replacement depth waits. Only an IOC can wait on a missed price."""
    s = r.s
    if not immediate_entry(s, o):
        return False
    # The first arrival is derived from the committed command. The only
    # mutable state is the existing ARRIVE timer, so replay cannot reset it.
    due = o.created_ms + s.config.order_latency_ms
    deadline = min(o.valid_until_ms, due + QUOTE_GRACE_MS)
    if o.execution == "GTC":
        # Only a consumed book can defer a direct GTC. Sweep the first valid
        # replacement even if we have to queue the entire original size.
        if s.now > due:
            check(s.now < deadline and s.book_ms > due, "STALE_BOOK")
        return False
    if s.now > due:
        check(s.now < deadline, "IOC_REMAINDER")
        check(s.book_ms > due, "STALE_BOOK")
        return False
    # Only a fresh, valid book can show a price miss. Any executable
    # quantity, however small, must be taken now and only once.
    levels = s.book.asks if o.side > 0 else s.book.bids
    best = next((price for price, size in levels if size), None)
    if s.gaps or (best is not None and o.side * (best - o.limit_px) <= 0):
        return False
    r.schedule("ARRIVE", o.order_id, deadline)
    r.record("ENTRY_QUOTE_WAIT", order_id=o.order_id, book_ms=s.book_ms,
             book_id=s.book.book_id, best_px=best, limit_px=o.limit_px, until_ms=deadline)
    return True


def _pending(s):
    if s and s.plan and s.plan.started_ms is None and not s.account.qty:
        return next((o for o in s.live() if o.status == "PENDING"
                     and (o.trigger or immediate_entry(s, o))), None)


def in_transit_until(s):
    """Next execution check, including a bounded wait for replacement depth."""
    o = _pending(s)
    if o is not None and (not o.trigger or o.triggered_ms is not None):
        return s.timers["ARRIVE/" + o.order_id][0]


def needs_flow(s):
    o = _pending(s)
    return bool(o and o.awaiting_trigger and "min_flow_pct" in o.trigger)


def _miss(r, order, reason, px):
    """One diagnostic per cause, never one entry per market print."""
    m = r.s.plan.mandate
    if not m or reason in m.get("misses", []):
        return
    m.setdefault("misses", []).append(reason)
    r.record("ENTRY_UNCONFIRMED", order_id=order.order_id, decision_id=order.decision_id,
             trade_ms=r.s.trade_ms, observed=px, reason=reason)


def pause_close(r, transport):
    """Only an unstarted, future close can survive a brief WS reconnect."""
    s, plan = r.s, r.s.plan
    o = _pending(s)
    if (not o or not o.awaiting_trigger or o.trigger_step or "close_tf" not in o.trigger
            or not plan.mandate or plan.validity != "valid" or plan.exit_reason
            or plan.mandate["conditions"]["entry"].get("pause_before_first_close") != "WS_RECONNECT"
            or plan.mandate["revoked"] or s.frozen or s.mode != "RUNNING"
            or len(s.live()) != 1):
        return False
    m = plan.mandate
    if "entry_pause" in m:
        return s.now < m["entry_pause"]["until"]
    if transport == "PRECONNECT_TRADES":
        return False
    # Never bridge a required entry or invalidation close. The outage
    # budget is shared by all streams and cannot restart on each retry.
    width = WINDOW_MS[o.trigger["close_tf"]]
    last = m.get("entry_close", {}).get("ms", o.created_ms)
    end = (last // width + 1) * width
    until = min(end, m.get("close_ms", end), s.now + s.config.stale_ms)
    if until <= s.now:
        return False
    m["entry_pause"] = dict(start=s.now, until=until)
    m.pop("entry_close", None)
    m.pop("close_px", None)
    r.schedule("MANDATE_GAP", plan.plan_id, until)
    r.record("ENTRY_PAUSED", order_id=o.order_id, until_ms=until, reason=transport)
    r.dirty = True
    return True


def _flow(r, o, px, flow5, evidence):
    if "min_flow_pct" not in o.trigger:
        return True
    if flow5 is None:
        _miss(r, o, "FLOW_UNAVAILABLE", px)
        return False
    buy, sell = map(decimal, flow5)
    same = buy if o.side > 0 else sell
    pct = o.trigger["min_flow_pct"]
    if buy + sell <= 0 or same * 100 < pct * (buy + sell):
        _miss(r, o, "FLOW_BELOW_MIN", px)
        return False
    evidence.update(flow5=flow5, min_flow_pct=pct)
    return True


def _trigger(r, order):
    order.triggered_ms = r.s.now
    r.schedule("ARRIVE", order.order_id, r.s.now + r.s.config.order_latency_ms)
    r.record("ENTRY_TRIGGERED", order_id=order.order_id)


def _close_step(r, order, px, flow5):
    """Use distinct sequenced HL prints on opposite sides of a UTC boundary.

    The first print of the next bar seals the last print of the prior one.
    Only this new print can start the retest. Never read the candle cache,
    replay a pre-admission price, or bridge a missing interval.
    """
    s, path = r.s, order.trigger
    m = s.plan.mandate
    width = WINDOW_MS[path["close_tf"]]
    previous = m.get("entry_close")
    last_ms = previous["ms"] if previous else order.created_ms
    end = (last_ms // width + 1) * width
    if s.trade_ms >= end:
        # Never carry a close across an empty bar.
        if not previous or s.trade_ms >= end + width:
            _miss(r, order, "CLOSE_UNAVAILABLE", px)
            r.cancel(order, "DATA_GAP")
            return False
        close, threshold = decimal(previous["px"]), decimal(path["value"])
        hit = close >= threshold if path["operator"] == ">=" else close <= threshold
        r.record("ENTRY_CLOSE_CHECK", order_id=order.order_id, decision_id=order.decision_id,
                 tf=path["close_tf"], end_ms=end, trade_ms=last_ms, observed=close,
                 threshold=threshold, matched=hit)
        evidence = {}
        direct = path.get("on_close")
        if hit and (not direct or _flow(r, order, px, flow5, evidence)):
            del m["entry_close"]
            order.trigger_step = 1
            r.trigger_dirty = True
            r.record("ENTRY_TRIGGER_STEP", order_id=order.order_id, step=1, trade_ms=last_ms,
                     observed=close, threshold=threshold, close_tf=path["close_tf"], end_ms=end, **evidence)
            if direct:
                _trigger(r, order)
                return False
            return True
    m["entry_close"] = dict(ms=s.trade_ms, px=format(px, "f"))
    return False


def on_admission(r, order):
    """Evaluate the first price step against the delivery cut's fresh print."""
    mandate = r.s.plan.mandate
    mode = mandate and mandate["conditions"]["entry"].get("at_admission")
    if not mode:
        return
    px = decimal(mandate["context"]["last_trade"])
    if r.s.plan.triggered(px):
        r.cancel(order, "TRIGGER_INVALIDATED")
        return
    if mode == "LAST_TRADE":
        _advance(r, order, px, mandate["trade_stamp"].get("flow5"))


def on_trade(r, px, flow5=None):
    s = r.s
    o = _pending(s)
    # A direct GTC has no print trigger. Its mark/close invalidation and
    # protection still apply while waiting for replacement depth.
    if not o or o.execution == "GTC" or s.trade_ms <= o.created_ms:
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
    m = s.plan.mandate
    if m and "entry_pause" in m:
        pause = m["entry_pause"]
        if (s.gaps or s.now >= pause["until"] or not s.fresh("Mark") or not s.fresh("Book")
                or min(s.trade_ms, s.book_ms, s.mark_ms) <= pause["start"]):
            return
        del m["entry_pause"]
        s.timers.pop("MANDATE_GAP/" + s.plan.plan_id)
        m["entry_close"] = dict(ms=s.trade_ms, px=format(px, "f"))
        r.record("ENTRY_RESUMED", order_id=o.order_id, elapsed_ms=s.now - pause["start"])
        r.dirty = True
        return
    if "close_tf" in path and not o.trigger_step and not _close_step(r, o, px, flow5):
        return
    _advance(r, o, px, flow5)


def _advance(r, o, px, flow5):
    s, path = r.s, o.trigger
    remaining = path.get("then", [])
    evidence = {}
    if "zone" in path:
        low, high = map(decimal, path["zone"])
        m = s.plan.mandate
        if m:
            previous = m.get("last_print", m["context"]["last_trade"])
            if previous and (decimal(previous) < low <= high < px or px < low <= high < decimal(previous)):
                _miss(r, o, "ZONE_SKIPPED", px)
            m["last_print"] = format(px, "f")
        if not low <= px <= high:
            return
        evidence["zone"] = path["zone"].copy()
    else:
        threshold = decimal(path["value"] if not o.trigger_step else remaining[o.trigger_step - 1])
        above = (path["operator"] == ">=") != bool(o.trigger_step % 2)
        if (px < threshold if above else px > threshold):
            return
        evidence["threshold"] = threshold
    if o.trigger_step == len(remaining) and not _flow(r, o, px, flow5, evidence):
        return
    # One distinct, sequenced print per step. No interpolation between ticks.
    o.trigger_step += 1
    r.trigger_dirty = True
    r.record("ENTRY_TRIGGER_STEP", order_id=o.order_id, step=o.trigger_step,
             trade_ms=s.trade_ms, observed=px, **evidence)
    if o.trigger_step > len(remaining):
        _trigger(r, o)


def on_book(r):
    s = r.s
    o = _pending(s)
    if o and not o.trigger:
        due = o.created_ms + s.config.order_latency_ms
        if s.book_ms > due and due < s.now < min(o.valid_until_ms, due + QUOTE_GRACE_MS):
            # Only a post-arrival snapshot can release the wait. Let all
            # same-cut safety events win before the final risk check.
            r.schedule("ARRIVE", o.order_id, s.now)
        return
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
    # The delivery quote can already be newer than the observed trade.
    # Ordinary post-registration hits still require a subsequent snapshot.
    current = o.triggered_ms == o.created_ms and s.book_ms >= s.trade_ms
    if s.book is None or (s.book_ms <= o.triggered_ms and not current):
        # The print often consumes the previous quote. Never fill from it.
        r.schedule("ARRIVE", o.order_id, deadline)
        return False
    return True
