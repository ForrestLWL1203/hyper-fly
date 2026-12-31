"""Lossless price runs for a single decision snapshot. No trading authority here."""

from fly.precision import ZERO, decimal


def _identity(state, order, serial):
    """Do not let similar prices merge separate authorizations."""
    o = order
    if (not o.can_rest or o.filled or o.canceled or o.parent
            or o.fallback_px is not None or o.order_id in state.receipts
            or o.plan_id != state.plan.plan_id):
        return None
    if o.status == "RESTING" and (o.position_bound or o.accepted_ms + o.ttl > state.now):
        timing = o.accepted_ms, o.reason
    elif o.status == "PENDING" and state.plan.position_policy >= 4:
        timing = state.timers["ARRIVE/" + o.order_id][0], o.valid_until_ms
    else:
        return None
    if o.origin == "TP_LADDER":
        # Attached levels each have a distinct generated command ID. They may
        # share a line only for contiguous levels of the same activation batch.
        prefix, _, index = o.batch_id.rpartition(".")
        if prefix != f"{o.plan_id}.tp" or not index.isdecimal():
            return None
        level = int(index)
        ladder = state.plan.ladder
        if (not ladder or level >= len(ladder) or decimal(ladder[level]["qty"]) != o.qty
                or decimal(ladder[level]["limit_px"]) != o.limit_px):
            return None
        batch = level - serial
    elif o.origin == "AI":
        batch = o.command_id, o.batch_id
    else:
        return None
    return (o.decision_id, o.origin, batch, o.action, o.usage, o.side, o.execution, o.add_kind,
            o.opening, o.complete_entry, o.created_ms, timing, o.ttl, o.remaining)


def _runs(rows):
    """Yield half-open runs. Singletons, duplicate prices and pairs stay literal."""
    start = 0
    while start < len(rows):
        key, px = rows[start]
        end = start + 1
        if key is not None and end < len(rows):
            step = rows[end][1] - px
            while (step and end < len(rows) and rows[end][0] == key
                   and rows[end][1] - rows[end - 1][1] == step):
                end += 1
        if end - start < 3:
            end = start + 1
        yield start, end
        start = end


def order_runs(state, live, refs):
    """The short IDs shown as a range must contain no hidden or missing IDs."""
    rows = []
    for i, order in enumerate(live):
        serial = int(refs[order.order_id][1:])
        key = _identity(state, order, serial)
        # The offset changes at a gap, even when adjacent live prices align.
        rows.append(((key, serial - i) if key else None, order.limit_px))
    for start, end in _runs(rows):
        yield live[start:end]


def remaining_targets(state, number):
    """Show only unattached TP quantities, never count them as live orders."""
    p = state.plan
    elapsed = state.now - p.started_ms if p.started_ms is not None else 0
    allocated = ZERO
    pending, unused = [], []
    for i, level in enumerate(p.ladder):
        qty = decimal(level["qty"])
        used = level.get("allocated", ZERO)
        allocated += used
        price = decimal(level["limit_px"])
        ttl = level["rest_ttl_ms"] - elapsed if "rest_ttl_ms" in level else None
        if level.get("due"):
            pending.append(((level["due"], ttl, i), price))
        if qty > used:
            unused.append(((qty - used, ttl, i - len(unused)), price))
    if not pending and not unused:
        return ""

    def levels(items):
        parts = []
        for a, b in _runs(items):
            (qty, ttl, _), px = items[a]
            amount = f"{number(qty)}@{number(px)}"
            if b - a > 1:
                amount = (f"{b-a}档各{amount}至{number(items[b-1][1])}"
                          f"步{number(items[a+1][1] - px)}")
            expiry = "首成起" if p.started_ms is None else "余"
            parts.append(amount + ("(随仓有效)" if ttl is None else
                                   f"({expiry}{ttl}ms)" if ttl > 0 else "(已过期)"))
        return "/".join(parts)

    text = f" 附带止盈累计已分配{number(allocated)}" if allocated else " 附带止盈"
    if pending:
        text += " 已分配待挂" + levels(pending)
    if unused:
        # After the one entry (including its IOC child) is settled, new ADDs
        # cannot activate its unused targets. Don't advertise phantom orders.
        if (p.single_entry and p.started_ms is not None and not state.receipts
                and not any(o.primary_entry(p) for o in state.live())):
            text += " 首仓已结束，未分配部分不再激活"
        else:
            text += " 未分配" + levels(unused) + "，仅按后续开仓实成依次激活"
    return text
