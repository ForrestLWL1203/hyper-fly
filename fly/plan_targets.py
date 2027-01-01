"""Single-use, fill-backed profit targets for a validated plan mandate."""
from . import execution_plan, matching
from .model import check
from .orders import build_orders
from .precision import ZERO, decimal, lot


def _unavailable(r, qty, reason, batch_id=""):
    r.record("TP_UNAVAILABLE", plan_id=r.s.plan.plan_id, batch_id=batch_id,
             reason=reason, qty=qty)
    r.revoke_mandate(reason)


def _group(plan, order):
    # Group zero pools primary fills (including completion) and shared adds.
    # The remaining indices follow the proposal, not arrival or fill order.
    mandate = plan.mandate
    if plan.counts_as_add(order):
        ids = mandate.get("add_ids", [])
        check(order.intent_id in ids, "UNKNOWN_TARGET_GROUP")
        i = ids.index(order.intent_id)
        if mandate["proposal"]["adds"][i].get("targets", "SHARED") != "SHARED":
            return str(i + 1)
    return "0"


def _targets(mandate, group):
    p = mandate["proposal"]
    return p["targets"] if group == "0" else p["adds"][int(group) - 1]["targets"]


def _pending(plan):
    groups = plan.mandate.get("exits", {})
    for group in sorted(groups, key=int):
        targets = _targets(plan.mandate, group)
        for i, slot in enumerate(groups[group]):
            if decimal(slot["due"]):
                yield f"{plan.plan_id}.tp.{group}.{i}", targets[i], slot


def _slot(plan, order):
    if not plan or not plan.mandate or order.origin != "TP_LADDER":
        return None
    group, index = order.batch_id.rsplit(".", 2)[-2:]
    return plan.mandate["exits"][group][int(index)]


def on_fill(r, order, qty):
    """Allocate increments once. A fill has already changed the real ledger."""
    plan = r.s.plan
    if not plan or not plan.mandate or not qty:
        return
    if order.reduce_only:
        slot = _slot(plan, order)
        if slot:
            slot.update(retired=True, due="0")
        # The engine resizes live orders. Clip unsubmitted inventory too,
        # before a racing add could make an already sold lot appear available.
        room = abs(r.s.account.qty) - sum(
            (o.remaining for o in r.s.live() if o.origin == "TP_LADDER"), ZERO)
        for _, _, pending in _pending(plan):
            keep = min(decimal(pending["due"]), max(room, ZERO))
            pending["due"] = format(keep, "f")
            room -= keep
        r.dirty = True
        return
    if plan.exit_reason:
        return

    # Avoid an import cycle through the planning layer's replay helpers.
    from .decision.plan_cost import _allocate
    try:
        group = _group(plan, order)
        targets = _targets(plan.mandate, group)
        groups = plan.mandate.setdefault("exits", {})
        slots = groups.setdefault(group, [dict(allocated="0", due="0") for _ in targets])
        total = qty + sum((decimal(slot["allocated"]) for slot in slots), ZERO)
        sizes = _allocate(targets, total, lot(r.s.config.sz_decimals))
    except ValueError as exc:
        _unavailable(r, qty, str(exc))
        return
    # At lot boundaries a middle share can round down as total size grows.
    # Never claw back a submitted slice or allocate more than this fill.
    left = qty
    for i, (size, slot) in enumerate(zip(sizes, slots, strict=True)):
        prior = decimal(slot["allocated"])
        part = min(left, max(ZERO, size - prior))
        if part:
            left -= part
            slot["allocated"] = format(prior + part, "f")
            if slot.get("retired"):
                _unavailable(r, part, "TARGET_RETIRED", f"{plan.plan_id}.tp.{group}.{i}")
            else:
                slot["due"] = format(decimal(slot["due"]) + part, "f")
    r.dirty = True


def on_cancel(r, order, reason):
    """An explicit withdrawal supersedes any automatic retry for that level."""
    slot = _slot(r.s.plan, order)
    if slot:
        slot.update(retired=True, withdrawn=True, due="0")
        r.dirty = True
        if not r.s.plan.exit_reason:
            r.revoke_mandate(reason)


def on_finish(r, order, reason):
    """Called before cancel() consumes the order's remaining quantity."""
    slot = _slot(r.s.plan, order)
    if not slot or not order.remaining or r.s.plan.exit_reason:
        return
    if (order.position_bound and order.status == "PENDING" and not slot.get("retired")
            and reason in ("RECONCILING", "TRADE_GAP", "STALE_BOOK", "STALE_MARK")):
        slot["due"] = format(decimal(slot["due"]) + order.remaining, "f")
    elif not slot.get("withdrawn"):
        # Separate children can fail at a single price. Closing the level
        # to future allocations does not account for a sibling's remainder.
        slot.update(retired=True, due="0")
        _unavailable(r, order.remaining, reason, order.batch_id)
    r.dirty = True


def refresh(r):
    """Use ordinary reduce-only admission. A resting exit has no time limit."""
    s, plan = r.s, r.s.plan
    if (not plan or not plan.mandate or plan.started_ms is None or not s.account.qty
            or plan.exit_reason or plan.adjustment or execution_plan.target_block(s)):
        return
    live = s.live()
    if any(o.usage in ("IMMEDIATE_CLOSE", "IMMEDIATE_REDUCE") for o in live):
        return
    room = abs(s.account.qty) - sum((o.remaining for o in live if o.reduce_only), ZERO)
    for batch_id, target, slot in _pending(plan):
        due = decimal(slot["due"])
        if target["execution"] == "IOC":
            if not matching.match_ioc(s.book, -plan.side, due, target["limit_px"], consume=False):
                continue
            slot["retired"] = True
        slot["due"] = "0"
        r.dirty = True
        qty = min(room, due)
        try:
            check(qty > 0, "REDUCE_LIMIT")
            plan.tp_generation += 1
            until, _ = execution_plan.target_window(s, target, plan.started_ms)
            spec = dict(command_id=f"~tp/{plan.plan_id}/{plan.tp_generation}",
                        decision_id=plan.mandate["proposal"]["id"], action="REDUCE", qty=qty,
                        limit_px=target["limit_px"], execution=target["execution"],
                        valid_until_ms=until)
            order, = build_orders(spec, s.config, plan, s.now)
            order.origin, order.batch_id = "TP_LADDER", batch_id
            order.leverage = plan.leverage
            if not r.review([order], plan):
                raise ValueError(r.log[-1]["reason"])
            room -= qty
            if qty < due:
                _unavailable(r, due - qty, "REDUCE_LIMIT", batch_id)
        except ValueError as exc:
            slot["retired"] = True
            _unavailable(r, due, str(exc), batch_id)
