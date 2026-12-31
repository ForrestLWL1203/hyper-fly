"""A bounded in-flight wait can only lose permissions, never gain a new one."""

from fly.model import supports_policy
from fly.wake.scheduler import idle_account


def _exit_changes(state, records):
    """Accept known passive fills, their plumbing, funding and market recovery only."""
    plan = state.plan
    if not plan or not state.account.qty or plan.exit_reason or plan.adjustment or plan.trim_pending:
        return
    causes = set()
    for row in records:
        kind = row["kind"]
        if kind == "FUNDING":
            if row["plan_id"] != plan.plan_id:
                return
            causes.add("FUNDING")
        elif kind == "FILL":
            if row["role"] != "maker" or row["plan_id"] != plan.plan_id:
                return
            causes.add("MAKER_FILL")
        elif kind in ("GAP", "MARK_GAP_PROTECTION"):
            causes.add("MARKET_GAP")
        elif kind in ("CANCEL_REQUEST", "ORDER_END"):
            if row["reason"] not in (
                "FILLED", "RESIZE_TP", "IMMEDIATE_REDUCE", "DATA_GAP", "QUEUE_UNCERTAIN"
            ):
                return
            causes.add(row["reason"])
        elif kind in ("QUEUE_PAUSED", "QUEUE_RESUMED"):
            causes.add("MARKET_GAP")
        elif kind in ("APPROVED", "RESTING"):
            # A maker add can resize an attached target and cause a later
            # resting acknowledgement while the very same call is pending.
            order = state.orders.get(row.get("order_id") or row.get("command_id"))
            if not order or order.origin not in ("TP", "TP_LADDER") or order.plan_id != plan.plan_id:
                return
            causes.add("RESIZE_TP")
        else:
            return
    return causes


class Revalidation:
    """One ticket, one original deadline. A restart always discards this evidence."""

    def __init__(self, ticket):
        facts = ticket.frame.facts
        self.enabled = supports_policy(facts["protocol"], 8)
        self.version = facts["account_version"]
        self.position = facts["protocol"]["position"]
        self.plan_id = facts["plan_id"]
        self.causes = set()
        self.binding = None

    @property
    def exit_only(self):
        return self.plan_id is not None and bool(self.causes)

    @property
    def idle_wait_only(self):
        return self.plan_id is None and bool(self.causes)

    def observe(self, decision, before, state, records, batch):
        # Also called on a preview of the response cut. Repeated observations
        # only union the same reason codes and can never restore authority.
        if before is None:
            return "STALE_REQUEST"
        gap = decision.observe_gap(state, records, batch)
        if not gap and before.version == state.version:
            return
        reject = gap or "STALE_REQUEST"
        if (not self.enabled or state.frozen or state.receipts
                or before.mode != state.mode or before.config_version != state.config_version):
            return reject
        if self.plan_id is None:
            if (gap or not idle_account(state) or not records
                    or any(r["kind"] != "FUNDING" or r["qty"] or r["amount"] for r in records)):
                return reject
            self.causes.add("ZERO_FUNDING")
        else:
            if (not state.plan or state.plan.plan_id != self.plan_id
                    or before.account.qty * state.plan.side <= 0):
                return reject
            changes = _exit_changes(state, records)
            if not changes:
                return reject
            self.causes.update(changes)

    def absorbs(self, request):
        return (self.exit_only and "MAKER_FILL" in self.causes and bool(request["observations"])
                and all(o["reason"] in ("ALO_FILLED", "REDUCE_RESULT") and o["plan_id"] == self.plan_id
                        for o in request["observations"]))

    def audit(self, state):
        self.binding = dict(original_version=self.version, original_qty=self.position,
                            current_version=state.version, current_qty=format(state.account.qty, "f"),
                            causes=sorted(self.causes))
