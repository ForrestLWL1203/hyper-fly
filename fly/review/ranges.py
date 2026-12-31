"""Attribute authorized ranges at a verified review cut, without replaying the strategy."""

from collections import Counter, defaultdict
from decimal import localcontext

from fly.precision import CONTEXT, ZERO, decimal


def _status(row, spec, orders, filled, pending, aborted):
    cid = row["command_id"]
    if row["outcome"] not in ("APPROVED", "ACCEPTED"):
        return "REJECTED", row.get("reason")
    if cid in aborted:
        return "ABORTED", aborted[cid]
    if cid == pending:
        return "PENDING", None
    if not orders:
        # An attached TP has no order before the entry fills and allocates it.
        return ("UNACTIVATED" if spec["kind"] == "TP" else "UNKNOWN"), None
    if filled:
        return ("FILLED" if filled == decimal(spec["qty"]) else "PARTIAL"), None
    return ("WORKING" if any(o.active for o in orders) else "UNFILLED"), None


def summarize_ranges(state, rows, rounds, *, start, aborted, tp_failures, expiry_failures):
    """One case per decision and purpose. Rows, orders and fills must already be cut.

    Exact orders, old journals and replies rejected before binding carry no range
    metadata. Never recover a missing authorization by guessing from prices.
    """
    groups = {}
    for row in rows:
        for spec in (row.get("notes") or {}).get("ranges", ()):
            if spec.get("v") == 1:
                groups[row["command_id"], spec["kind"]] = row, spec
    if not groups:
        return []

    phases = {r["plan_id"]: r for r in rounds}
    adjustment = state.plan and state.plan.adjustment
    pending = adjustment["command"]["command_id"] if adjustment else None
    # Only fresh AI legs and attached targets create slots. REPLACE and EXPIRY
    # inherit the original intent, even if a MANAGE also adds a NEW range.
    owners, openings = {}, {}
    for order in state.orders.values():
        if order.action == "OPEN" and (order.decision_id, "TP") in groups:
            openings[order.decision_id] = order.plan_id
        if order.origin not in ("AI", "TP_LADDER"):
            continue
        tp = order.origin == "TP_LADDER"
        # TP_LADDER carries plan_id as decision_id. A replaced OPEN may
        # authorize a different ladder under that same plan before first fill.
        entry = phases.get(order.plan_id, {}).get("entry_command_id")
        key = (entry or order.decision_id, "TP") if tp else (order.decision_id, order.action)
        if key in groups:
            # A single TP level can activate in slices on different entry fills.
            slot = order.batch_id if tp else order.intent_id
            owners[order.plan_id, order.intent_id] = key, slot
    ordered, matched = defaultdict(list), defaultdict(list)
    by_id = {}
    for order in state.orders.values():
        owner = owners.get((order.plan_id, order.intent_id))
        if owner:
            by_id[order.order_id] = owner
            ordered[owner[0]].append(order)
    for fill in state.fills:
        owner = by_id.get(fill["order_id"])
        if owner:
            matched[owner[0]].append(fill)

    cases = []
    with localcontext(CONTEXT):
        for key, (row, spec) in groups.items():
            cid, kind = key
            orders, fills = ordered[key], matched[key]
            pid = orders[0].plan_id if orders else (row.get("holding") or {}).get("plan_id")
            if not pid and row["action"] == "OPEN":
                pid = openings.get(cid, cid)
            phase = phases.get(pid)
            filled = sum((f["qty"] for f in fills), ZERO)
            status, reason = _status(row, spec, orders, filled, pending, aborted)
            canceled = Counter(o.reason for o in orders if o.canceled and o.reason)
            errors = Counter(expiry_failures[o.order_id] for o in orders if o.order_id in expiry_failures)
            if kind == "TP" and (not phase or phase.get("entry_command_id", cid) == cid):
                errors.update(tp_failures.get(pid, {}))
            # A deferred TP is returned to the ladder for reconciliation.
            # Charging the same quantity again on retry overstates activation.
            original = [
                o for o in orders
                if o.origin == "AI" or (o.origin == "TP_LADDER" and o.reason != "RECONCILING")
            ]
            side = ("BUY" if orders[0].side > 0 else "SELL") if orders else None
            cases.append(dict(
                command_id=cid,
                plan_id=pid,
                side=side,
                style_hash=row.get("style_hash"),
                why=row["notes"].get("why"),
                range=spec,
                phase=("CLOSED" if phase["closed_ms"] is not None else "ACTIVE") if phase else "NONE",
                cross_window=row["issued_ms"] < start or bool(phase and phase["cross_window"]),
                uncertain=bool(phase and phase["uncertain"]),
                status=status,
                reason=reason,
                canceled=dict(canceled),
                errors=dict(errors),
                orders=len(original),
                submitted_levels=len({by_id[o.order_id][1] for o in original}),
                submitted_btc=sum((o.original_target_qty or o.qty for o in original), ZERO),
                working_btc=sum((o.remaining for o in orders if o.active), ZERO),
                pending_btc=sum((o.remaining for o in orders if o.status == "PENDING"), ZERO),
                canceling_btc=sum((o.remaining for o in orders if o.status == "CANCEL_PENDING"), ZERO),
                fills=len(fills),
                filled_levels=len({by_id[f["order_id"]][1] for f in fills}),
                filled_btc=filled,
                # These are subsets, never extra fills on top of filled_btc.
                repriced_btc=sum((f["qty"] for f in fills
                                  if state.orders[f["order_id"]].origin != "TP_LADDER"
                                  and state.orders[f["order_id"]].decision_id != cid), ZERO),
                maker_btc=sum((f["qty"] for f in fills if f["role"] == "maker"), ZERO),
                taker_btc=sum((f["qty"] for f in fills if f["role"] == "taker"), ZERO),
                avg_px=sum((f["qty"] * f["px"] for f in fills), ZERO) / filled if filled else None,
                fees_usd=sum((f["fee"] for f in fills), ZERO),
            ))
    return cases
