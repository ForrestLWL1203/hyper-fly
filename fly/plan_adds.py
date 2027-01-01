"""Activate only the original proposal.1 increments on a protected position."""

from . import execution_plan, managed, matching
from .model import check, integer
from .orders import build_orders
from .precision import decimal


def _submit(r, legs, until, *, prior_stop=None):
    """One review for the entire contingent group. No clipping or retry."""
    s, plan = r.s, r.s.plan
    m = plan.mandate
    index = len(m["add_ids"])
    arrival = s.now + s.config.order_latency_ms
    check(arrival < until, "ADD_EXPIRED")
    check(s.fresh("Book"), "STALE_BOOK")
    cid = f"~add/{plan.plan_id}/{index + 1}"
    specs = [dict(leg, intent_id=f"~a{n}") for n, leg in enumerate(legs, index + 1)]
    command = dict(action="ADD", command_id=cid, decision_id=m["proposal"]["id"],
                   valid_until_ms=until, legs=specs)
    # Each fill can generate another set of children, including at a shared
    # price. Use the actual live count after the primary's partial fills.
    slots = sum(len(m["proposal"]["targets"] if leg["targets"] == "SHARED" else leg["targets"])
                for leg in legs)
    execution_plan.check_capacity(s, dict(action="MANAGE", add=legs, reduce=dict(count=slots)))
    orders = build_orders(command, s.config, plan, s.now)
    for order, leg in zip(orders, legs, strict=True):
        check(order.qty == decimal(leg["qty"]), "SIZE_PRECISION")
        check(order.limit_px == decimal(leg["limit_px"]), "PRICE_PRECISION")
        integer(arrival + order.ttl + s.config.cancel_latency_ms)
        order.leverage = plan.leverage
        order.add_kind = "ADVERSE" if leg["kind"] == "ADVERSE" else "ROLL"
        if order.add_kind == "ADVERSE":
            # A better actual first fill can put a proposed pullback above cost.
            check(plan.side * (order.limit_px - s.account.entry_px) < 0, "ADD_PATH_CHANGED")
        if order.execution == "ALO":
            matching.post_alo({}, s.book, order)

    offset = len(r.log)
    approved = r.review(orders, plan, prior_stop=prior_stop)
    receipt = r.log[offset]
    receipt.update(action="ADD", decision_id=command["decision_id"])
    check(approved, receipt["reason"])
    m["add_ids"].extend(o.intent_id for o in orders)
    r.record("PLAN_ADDS_ACTIVATED", command_id=cid, plan_id=plan.plan_id,
             decision_id=command["decision_id"], order_ids=[o.order_id for o in orders])
    return orders


def _trend(r, adds):
    s, plan = r.s, r.s.plan
    m = plan.mandate
    index = len(m["add_ids"])
    if index:
        previous = s.orders[m["trend_order"]]
        if previous.active:
            check(plan.side * (s.mark - decimal(adds[index - 1]["at_px"])) >= 0, "TREND_REVERSED")
            return
        check(previous.filled == previous.qty, "TREND_INCOMPLETE")
        if index == len(adds):
            return

    leg = adds[index]
    until = integer(plan.started_ms + leg["ttl_ms"])
    check(s.now < until, "ADD_EXPIRED")
    r.schedule("MANDATE_ADD", plan.plan_id, until)
    ready = plan.side * (s.mark - decimal(leg["at_px"])) >= 0
    proof = m.get("tightening")
    if proof is None:
        if not ready:
            return
        candidate = managed.tightened(s, plan, leg["stop_mark_px"])
        m["tightening"] = dict(prior_stop=format(plan.stop, "f"), version=candidate.protection_version,
                               time_ms=s.now, seq=s.seq)
        r.commit_plan(candidate)
        r.dirty = True
        return

    # Protection is local. A new reducer batch must observe the persisted
    # version. Another guard call in this batch (including a timer) is no ACK.
    if s.seq <= proof["seq"] or s.now <= proof["time_ms"] or any(
        row["kind"] == "PROTECTION_TIGHTENED" for row in r.log
    ):
        return
    check(plan.protection_version == proof["version"] and plan.stop == decimal(leg["stop_mark_px"]),
          "PROTECTION_CHANGED")
    check(ready, "TREND_REVERSED")
    if not s.fresh("Book"):
        return
    order, = _submit(r, [leg], until, prior_stop=decimal(proof["prior_stop"]))
    m["trend_order"] = order.order_id
    del m["tightening"]
    s.timers.pop("MANDATE_ADD/" + plan.plan_id, None)


def advance(r):
    """Called by guard after exits, protections and target allocation."""
    s, plan = r.s, r.s.plan
    if not plan or not plan.mandate or plan.mandate["revoked"]:
        return
    m = plan.mandate
    adds = m["proposal"]["adds"]
    if not adds:
        return
    try:
        # A mismatch can clear before the cancellation ACK for the primary
        # remainder. Retire the authority on the first disputed observation.
        check(not s.receipts and not s.frozen, "RECONCILING")
        if not s.account.qty or any(o.opening and o.intent_id == plan.primary_intent for o in s.live()):
            return
        if m["add_ids"] and adds[0]["kind"] == "ADVERSE":
            return  # Already submitted. Each resting order has its own TTL.
        check(s.mode == "RUNNING", "NOT_RUNNING")
        check(plan.validity == "valid" and not plan.uncertain, "PLAN_UNKNOWN")
        check(not plan.exit_reason and not plan.trim_pending and plan.increase_cut_ms is None,
              "EXIT_PENDING")
        check(not plan.protection_hold and not plan.triggered(s.mark), "PROTECTION_LOST")
        check(s.fresh("Mark"), "STALE_MARK")
        check(s.band == "NORMAL", "EXPOSURE_LIMIT")
        check(not plan.adjustment and not execution_plan.pending_change(s.live()), "INVENTORY_PENDING")
        if adds[0]["kind"] == "TREND":
            _trend(r, adds)
        elif s.fresh("Book"):
            # Resting TTL starts at simulated venue arrival. No delayed retries.
            _submit(r, adds, integer(s.now + s.config.order_latency_ms + 1))
    except ValueError as exc:
        r.revoke_mandate(str(exc))
