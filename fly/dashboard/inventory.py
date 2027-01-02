"""Read model for the eight-row inventory page, indexed by direction and start time."""

from bisect import bisect_left
from collections import defaultdict

from fly.decision.ledger import _REASONS, trigger_path
from fly.precision import ZERO
from .positions import TP_ORIGINS, _average, _entry_decision, _fill, _round, valuation

SIZE = 8
_FIELDS = "id symbol side leverage status qty entry price notional pnl opened closed stop tp".split()


def entry_status(order):
    """Execution of this authorization only, independent of later orders in the round."""
    if order.filled:
        return "FILLED" if order.filled == order.qty else "PARTIAL"
    if order.active:
        return "ARMED" if order.awaiting_trigger else "SUBMITTING"
    if order.reason == "TRIGGER_EXPIRED":
        return "EXPIRED"
    return "UNFILLED" if order.triggered_ms is not None else "REVOKED"


def entry_end(order):
    if order.reason == "PLAN_UNKNOWN":
        return "计划依据无法确认，已撤销授权"
    return _REASONS.get(order.reason, "委托已结束")


def _condition(o):
    t = o.trigger
    return dict(condition=f"{trigger_path(t)} · 已达 {o.trigger_step}/{1 + len(t.get('then', ()))}",
                expires=o.created_ms + t["ttl_ms"])


def _summary(item, orders, version):
    row = {k: item[k] for k in _FIELDS}
    row["pending"] = len(orders)
    if item["status"] != "closed":
        row["accountVersion"] = version
        # A resting entry is not inventory. Add/reduce orders carry their own progress below.
        opening = [o for o in orders if o.action == "OPEN"]
        if opening:
            row["progress"] = dict(
                filled=sum(o.filled for o in opening), qty=sum(o.qty for o in opening)
            )
        if item["status"] == "pending":
            row.update(qty=ZERO, notional=ZERO)
            if any(o.awaiting_trigger for o in opening):
                row["awaiting"] = True
    else:
        for key in ("notional", "stop", "tp"):
            del row[key]
    return row


def _order(o, exiting):
    row = dict(
        id=o.order_id,
        action="TP" if o.origin in TP_ORIGINS else o.action,
        price=o.limit_px,
        qty=o.qty,
        filled=o.filled,
        at=o.created_ms,
        execution=o.execution,
        cancelable=not exiting
        and (o.can_rest or (o.trigger is not None and o.status == "PENDING"))
        and o.status != "CANCEL_PENDING"
        and o.origin != "GUARD",
    )
    if o.awaiting_trigger:
        row.update(_condition(o))
    elif o.status == "PENDING":
        row["submitting"] = True
    elif o.status == "CANCEL_PENDING":
        row["cancelling"] = True
    return row


def _execution(order, rows, entry_id):
    px, _, qty = _average([(f["px"], f["qty"]) for f in rows])
    event = _fill(order, rows[-1], entry_id)
    fee = sum(f["fee"] for f in rows)
    return dict(
        id=order.order_id,
        action="MANUAL" if event["source"] == "手动" else event["action"],
        at=event["at"],
        price=px,
        qty=qty,
        requested=order.qty,
        # A marketable GTC can take first and make later, all under the same order ID.
        role="Maker+Taker" if len({f["role"] for f in rows}) > 1 else event["role"],
        fee=fee,
        pnl=sum(f["realized"] for f in rows) - fee,
        decisionId=event["decisionId"],
        cancelled=bool(order.canceled),
    )


class Inventory:
    """Build once per account mutation, then revalue only the open position on a quote."""

    def __init__(self, state, leverages, *, previous=None):
        groups = defaultdict(list)
        fills = defaultdict(list)
        funding = defaultdict(lambda: ZERO)
        for order in state.orders.values():
            groups[order.plan_id].append(order)
        for f in state.fills:
            fills[f["plan_id"]].append(f)
        for item in state.funding:
            funding[item["plan_id"]] += item["amount"]
        closed = {r["plan_id"]: r for r in state.rounds}
        self.rows = {}
        self.details = {}
        self.ended = {}
        self.active = state.live()
        self.current = None
        self.index = defaultdict(list)
        self.location = {}
        for pid, orders in groups.items():
            if previous and pid in closed and pid in previous.rows and pid != previous.current:
                # Closed order quantities and entry/exit prices are immutable.
                # A funding settlement is the only possible change to its net.
                prior = previous.details[pid]
                if (
                    prior[2]["funding"] == funding[pid]
                    and previous.rows[pid]["pnl"] == closed[pid]["net"]
                ):
                    self.rows[pid] = previous.rows[pid]
                    self.details[pid] = prior
                    continue
            live = [o for o in orders if o.active]
            if not fills.get(pid) and not live:
                # Keep zero-fill conditional entries in All, never in active
                # orders, position statistics or the quote/control projection.
                ended = [o for o in orders if o.action == "OPEN" and o.trigger]
                if not ended:
                    continue
                self.ended[pid] = ended
                # A later attempt can reuse the plan ID. Only reuse immutable
                # summaries when the last attempt is still the same order.
                if (previous and pid in previous.ended
                        and previous.ended[pid][-1].order_id == ended[-1].order_id):
                    self.rows[pid] = previous.rows[pid]
                    self.details[pid] = previous.details[pid]
                    continue
            item = _round(
                state,
                orders,
                fills.get(pid, []),
                funding[pid],
                (),
                closed.get(pid),
                leverages,
                None,
                None,
            )
            self.rows[pid] = row = _summary(item, live, state.version)
            if pid in self.ended:
                last = self.ended[pid][-1]
                row.update(status="cancelled", orderState=entry_status(last), entry=last.limit_px,
                           opened=last.created_ms, qty=ZERO, notional=None,
                           progress=dict(qty=last.qty, filled=ZERO))
                row.pop("accountVersion", None)
            self.details[pid] = (
                live,
                fills.get(pid, []),
                {k: item[k] for k in ("realized", "fees", "funding")},
            )
            if row["status"] not in ("closed", "cancelled"):
                self.current = pid
        for pid in sorted(self.rows, key=lambda key: self.rows[key]["opened"], reverse=True):
            row = self.rows[pid]
            self.location[pid] = len(self.index["", "all"]) // SIZE + 1
            tabs = ("all",) if pid in self.ended else ("all", "closed" if row["status"] == "closed" else "active")
            for side in ("", row["side"]):
                for tab in tabs:
                    self.index[side, tab].append(pid)
        self.times = {key: [-self.rows[pid]["opened"] for pid in ids] for key, ids in self.index.items()}
        longs = sum(self.rows[pid]["side"] == "LONG" for pid in fills if fills[pid])
        a = state.account
        self.stats = dict(
            initial=a.initial_cash,
            realized=a.cash - a.initial_cash,
            opens=len(fills),
            longs=longs,
            shorts=len(fills) - longs,
            closed=len(closed),
            wins=sum(r["net"] > 0 for r in state.rounds),
            holding=int(bool(a.qty)),
            pending=len(self.active),
        )

    def revalue(self, state, valid):
        mark, equity, available, pnl = valuation(state, self.active, valid)
        self.stats.update(equity=equity, available=available, unrealized=pnl)
        if self.current:
            row = self.rows[self.current]
            row["price"] = mark
            if state.account.qty:
                row.update(pnl=pnl, notional=None if mark is None else row["qty"] * mark)

    def page(self, kind, page, side, since, focus=None):
        counts = {
            tab: bisect_left(self.times.get((side, tab), ()), 1 - since)
            for tab in ("all", "active", "closed")
        }
        total = counts[kind]
        page = min(self.location.get(focus, page), max(1, (total + SIZE - 1) // SIZE))
        ids = self.index[side, kind][(page - 1) * SIZE : min(total, page * SIZE)]
        return dict(
            rows=[self.rows[pid] for pid in ids],
            page=page,
            total=total,
            counts=counts,
            summary=self.stats,
        )

    def detail(self, pid, state):
        if pid not in self.rows:
            return None
        live, fills, totals = self.details[pid]
        grouped = defaultdict(list)
        for f in fills:
            grouped[f["order_id"]].append(f)
        exiting = self.rows[pid]["status"] == "exiting"
        entry_id = _entry_decision(state, fills)
        executions = [_execution(state.orders[oid], details, entry_id) for oid, details in grouped.items()]
        result = dict(
            orders=[_order(o, exiting) for o in reversed(live)],
            fills=sorted(executions, key=lambda f: f["at"], reverse=True),
            **totals,
        )
        if pid in self.ended:
            result["ended"] = [
                dict(_condition(o), action="OPEN", at=o.created_ms, price=o.limit_px,
                     qty=o.qty, filled=ZERO, execution=o.execution, decisionId=o.decision_id,
                     orderState=entry_status(o), reason=entry_end(o))
                for o in reversed(self.ended[pid])
            ]
        return result
