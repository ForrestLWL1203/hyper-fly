"""Offline round attribution from committed fills and original dispatches only."""


def _identity(row):
    return dict(
        provider=row.get("provider"),
        model=row.get("model"),
        thinking=row.get("thinking"),
        style_hash=row.get("style"),
        template_hash=row.get("template"),
        config_version=row.get("config_version"),
        trader=row.get("trader"),
    )


def rounds(state, dispatched):
    """Group by first actual entry and all accepted managers, in dispatch order.

    A replacement is a new authorization. An automatic expiry IOC inherits
    its parent's authorization. Neither a manual exit nor an attached target
    constitutes a new model decision. Never infer missing links from timing.
    """
    members = {r["plan_id"]: {} for r in state.rounds}
    if state.plan and state.account.qty and state.plan.started_ms is not None:
        members[state.plan.plan_id] = {}

    # Ledger links also cover older frames lacking an explicit plan ID.
    links = {
        o.command_id: o.plan_id
        for o in state.orders.values()
        if o.origin in ("AI", "REPLACE") and o.action != "OPEN"
    }
    first, missing = {}, set()
    for fill in state.fills:
        pid = fill["plan_id"]
        if pid not in members:
            continue
        order = state.orders.get(fill["order_id"])
        if order and order.origin == "EXPIRY":
            order = state.orders.get(order.parent)
        if not order or order.plan_id != pid:
            missing.add(pid)
            first.setdefault(pid, None)
            continue
        if order.origin not in ("AI", "REPLACE"):
            continue
        cid = order.command_id
        first.setdefault(pid, cid if order.action == "OPEN" and pid != state.seed_plan else None)
        links[cid] = pid
        if dispatched.get(cid, {}).get("outcome") not in ("ACCEPTED", "APPROVED"):
            missing.add(pid)

    entries = {}
    for cid, decision in dispatched.items():
        if decision.get("outcome") not in ("ACCEPTED", "APPROVED"):
            continue
        pid = links.get(cid, decision.get("plan_id"))
        if pid not in members or (decision["action"] == "OPEN" and cid not in links):
            continue
        if decision.get("at_ms", 0) > state.now or not decision.get("provider"):
            missing.add(pid)
            continue
        identity = _identity(decision)
        members[pid][tuple(identity.values())] = identity
        if cid == first.get(pid) and decision["action"] == "OPEN":
            entries[pid] = identity

    return {
        pid: dict(
            entry=entries.get(pid),
            participants=list(labels.values()),
            mixed=len(labels) > 1,
            incomplete=pid not in entries or pid in missing,
        )
        for pid, labels in members.items()
    }
