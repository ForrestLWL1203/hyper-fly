"""Read-only order lifecycle observations after a committed paper event group."""

from dataclasses import asdict, dataclass, field
from decimal import Decimal, localcontext

from fly.model import check, identifier, integer, keys
from fly.precision import CONTEXT, ZERO, decimal, positive


def working_target(state, order):
    """A managed TP, including a profit-side limit exit placed during the round."""
    plan = state.plan
    if (not state.config.strategy or not plan or plan.position_policy < 9
            or not state.account.qty or order.plan_id != plan.plan_id
            or not order.reduce_only or not order.can_rest
            or order.status not in ("RESTING", "PARTIAL") or order.reason == "QUEUE_PAUSED"):
        return False
    if order.origin in ("TP", "TP_LADDER"):
        return True
    entry = state.account.entry_px
    return order.limit_px > entry if state.account.qty > 0 else order.limit_px < entry


def _unfilled_ioc(state, ended):
    """Aggregate the immediate legs of each decision, including legs that filled.

    A residual after an AI exit needs a new decision, never an implicit order.
    Stop, liquidation, manual, and shutdown exits retain their own retry loop.
    """
    if not state.config.strategy or not (state.mode == "RUNNING" or state.manage_paused):
        return
    groups = {}
    for oid in ended:
        o = state.orders[oid]
        if o.execution != "IOC" or o.origin not in ("AI", "REPLACE", "EXPIRY"):
            continue
        if o.reduce_only:
            if (not state.account.qty or not state.plan or state.plan.exit_reason
                    or state.plan.plan_id != o.plan_id):
                continue
            # A different exit can satisfy the trim during order latency.
            if o.reduce_floor is not None and abs(state.account.qty) <= o.reduce_floor:
                continue
        elif o.action != "OPEN" or not o.complete_entry or state.plan or state.account.qty:
            # Partial first fills already have ENTRY_RESULT. Do not chase one
            # empty leg of a ladder that is still waiting for its first fill.
            continue
        groups.setdefault(o.decision_id, []).append(o)
    for orders in groups.values():
        first = orders[0]
        causes = list(dict.fromkeys(o.reason for o in orders if o.canceled))
        # Revoked authorizations, vetoes and explicit cancels are not misses.
        if not any(c in ("IOC_REMAINDER", "STALE_BOOK", "EXPIRED", "REDUCE_LIMIT") for c in causes):
            continue
        yield dict(
            reason="EXIT_INCOMPLETE" if first.reduce_only else "ENTRY_MISSED",
            at_ms=state.now,
            order_id=first.order_id,
            action=first.action,
            requested=format(sum(o.qty for o in orders), "f"),
            filled=format(sum(o.filled for o in orders), "f"),
            position=format(state.account.qty, "f"),
            causes=causes,
        )


def _notice(order, now, reason, **evidence):
    return dict(
        reason=reason,
        order_id=order.order_id,
        intent_id=order.intent_id,
        plan_id=order.plan_id,
        origin=order.origin,
        action=order.action,
        at_ms=now,
        side="BUY" if order.side > 0 else "SELL",
        limit_px=format(order.limit_px, "f"),
        filled=format(order.filled, "f"),
        remaining=format(order.remaining, "f"),
        **evidence,
    )


@dataclass
class _Track:
    last_fill_ms: int | None = None
    due_ms: int | None = None
    stalled: bool = False
    missed: bool = False
    book_ms: int = -1
    away_ms: int | None = None
    # Closest first. Retain a newer, less close price until the older one expires.
    near: list = field(default_factory=list)

    def reset_quotes(self):
        self.near.clear()
        self.away_ms = None


@dataclass
class _Reduction:
    """One accumulator per open round. A zero amount is only a cooldown."""

    plan_id: str
    due_ms: int
    filled: Decimal = ZERO


class OrderWatch:
    """Observe each Store.apply_group result once, using that ledger's clock.

    Only a receipt can signal completion. Price evidence never infers a fill
    and never authorizes a cancel, replacement or taker order.
    """

    def __init__(self, stall_ms=30000, near_bps="3", away_bps="10", near_window_ms=60000):
        self.stall_ms = integer(stall_ms, minimum=1)
        self.near_bps = positive(near_bps)
        self.away_bps = positive(away_bps)
        check(self.near_bps < self.away_bps, "INVALID_ORDER_WATCH_BANDS")
        self.near_window_ms = integer(near_window_ms, minimum=1)
        self._seq = -1
        self._tracks = {}
        self._reduction = None

    @property
    def reduction_due_ms(self):
        if self._reduction and self._reduction.filled:
            return self._reduction.due_ms

    @property
    def next_due_ms(self):
        """A miss requires new quotes. Only a real fill can arm a timer."""
        times = [self.reduction_due_ms, *(t.due_ms for t in self._tracks.values())]
        return min((t for t in times if t is not None), default=None)

    def take_reduction(self, state, *, waking):
        """Merge the current burst into an earlier wake, or report it once due."""
        due = self.reduction_due_ms
        if due is None or (not waking and state.now < due):
            return
        item = self._reduction
        filled, item.filled = item.filled, ZERO
        item.due_ms = state.now + self.stall_ms
        return dict(
            reason="REDUCE_RESULT", plan_id=item.plan_id, at_ms=state.now,
            filled=format(filled, "f"), position=format(state.account.qty, "f"),
        )

    def to_dict(self):
        data = dict(
            version=1,
            seq=self._seq,
            config=dict(
                stall_ms=self.stall_ms,
                near_bps=format(self.near_bps, "f"),
                away_bps=format(self.away_bps, "f"),
                near_window_ms=self.near_window_ms,
            ),
            orders={oid: asdict(t) for oid, t in self._tracks.items()},
        )
        if item := self._reduction:
            data["reduction"] = dict(plan_id=item.plan_id, due_ms=item.due_ms, filled=format(item.filled, "f"))
        return data

    @classmethod
    def from_dict(cls, data):
        """Resume with the same paper ledger, after its corresponding checkpoint."""
        keys(data, "version seq config orders", "reduction")
        check(integer(data["version"]) == 1, "INVALID_ORDER_WATCH_VERSION")
        keys(data["config"], "stall_ms near_bps away_bps near_window_ms")
        result = cls(**data["config"])
        result._seq = integer(data["seq"], minimum=-1)
        if "reduction" in data:
            row = data["reduction"]
            keys(row, "plan_id due_ms filled")
            identifier(row["plan_id"])
            filled = decimal(row["filled"])
            check(filled >= ZERO, "INVALID_REDUCTION")
            result._reduction = _Reduction(row["plan_id"], integer(row["due_ms"]), filled)
        check(isinstance(data["orders"], dict), "INVALID_ORDER_WATCH_STATE")
        for oid, row in data["orders"].items():
            keys(row, "last_fill_ms due_ms stalled missed book_ms away_ms near")
            check(isinstance(oid, str) and oid, "INVALID_ORDER_WATCH_ID")
            check(all(type(row[k]) is bool for k in ("missed", "stalled")), "INVALID_WATCH_FLAG")
            for key in ("last_fill_ms", "due_ms", "away_ms"):
                if row[key] is not None:
                    integer(row[key])
            integer(row["book_ms"], minimum=-1)
            track = _Track(**row)
            track.near = [[integer(t), format(positive(px), "f")] for t, px in track.near]
            result._tracks[oid] = track
        return result

    def observe(self, state, records):
        """Consume committed paper state and records without mutating either."""
        if state.seq <= self._seq:
            return []
        with localcontext(CONTEXT):
            result = self._observe(state, records)
        self._seq = state.seq
        return result

    def _observe(self, state, records):
        now, output, fills, ended = state.now, [], {}, []
        plan = state.plan
        review = (plan and plan.position_policy >= 2 and not plan.exit_reason and state.account.qty
                  and (state.mode == "RUNNING" or state.manage_paused))
        window = self._reduction
        if window and (not review or window.plan_id != plan.plan_id
                       or (not window.filled and now >= window.due_ms)):
            self._reduction = None
        interrupted = bool(state.gaps.intersection({"Book", "Trade"}))
        for rec in records:
            # ROUND_CLOSED is emitted only after the final fill, cancellation
            # and receipt. Consume that edge once, never infer it from history.
            if (rec["kind"] == "ROUND_CLOSED" and rec["closed_ms"] == now
                    and state.config.strategy and state.mode == "RUNNING" and not plan):
                if rec["reason"] == "STOP":
                    output.append(dict(reason="STOP_RESULT", at_ms=now, plan_id=rec["plan_id"]))
                elif rec["reason"] == "FLAT" and state.fills:
                    # A final maker fill can precede an outstanding add's
                    # cancellation receipt. Same-batch fills are handled below.
                    last = state.fills[-1]
                    if last["plan_id"] == rec["plan_id"] and last["order_id"] not in fills:
                        exit_order = state.orders[last["order_id"]]
                        if exit_order.reduce_only and exit_order.can_rest and exit_order.status == "FILLED":
                            output.append(_notice(exit_order, now, "ALO_FILLED"))
            if rec["kind"] == "GAP" and rec["stream"] in ("Book", "Trade"):
                # The stream can already have recovered by group end.
                interrupted = True
            if rec["kind"] == "FILL" and rec["time_ms"] == now:
                oid = rec["order_id"]
                fills[oid] = fills.get(oid, ZERO) + rec["qty"] if review else ZERO
            if rec["kind"] == "ORDER_END" and rec["time_ms"] == now:
                ended.append(rec["order_id"])
        if ended:
            output.extend(_unfilled_ioc(state, ended))
        incomplete = {state.orders[e["order_id"]].decision_id for e in output
                      if e["reason"] == "EXIT_INCOMPLETE"}
        for oid in fills:
            order = state.orders[oid]
            if review and order.reduce_only and order.origin != "GUARD" and order.plan_id == plan.plan_id:
                # Failed IOC legs already have one aggregate EXIT_INCOMPLETE.
                # A resting completion belongs to this burst, not ALO_FILLED too.
                if order.execution != "IOC" or order.decision_id not in incomplete:
                    if not self._reduction:
                        self._reduction = _Reduction(plan.plan_id, now + min(1000, self.stall_ms))
                    self._reduction.filled += fills[oid]
                continue
            if order.origin == "GUARD" and order.usage == "DEFENSIVE_TRIM":
                plan = state.plan
                if (not plan or plan.plan_id != order.plan_id or plan.exit_reason
                        or not state.account.qty or not (state.mode == "RUNNING" or state.manage_paused)):
                    continue
                # One authorization can span many IOC children. Notify on its
                # first partial fill and completion, never on each depth retry.
                # The plan counts only these fills, not competing maker exits.
                remaining = Decimal(0)
                if plan.trim_pending and plan.trim["command_id"] == order.command_id:
                    remaining = Decimal(plan.trim["qty"])
                    if Decimal(plan.trim["filled_qty"]) != order.filled:
                        continue
                output.append(dict(
                    reason="TRIM_RESULT", at_ms=now, order_id=oid,
                    filled=format(order.filled, "f"), remaining=format(remaining, "f"),
                    position=format(state.account.qty, "f"),
                ))
                continue
            # A real final print wins even if a cancellation was in transit.
            # A GTC primary entry reports its actual taker share via ENTRY_RESULT.
            if order.execution == "GTC" and order.primary_entry(state.plan) and not state.plan.exit_reason:
                continue
            if order.can_rest and order.status == "FILLED":
                if (state.config.strategy and plan and plan.exit_reason == "FLAT"
                        and order.reduce_only and not state.account.qty):
                    # Still settling. Wait for ROUND_CLOSED before inviting a new decision.
                    continue
                output.append(_notice(order, now, "ALO_FILLED"))

        # One result after the actual IOC or after cancellation without an
        # IOC. Never wake in between authorizing a child and its execution.
        for oid in ended:
            order = state.orders[oid]
            if not order.complete_entry:
                continue
            original = state.orders[order.parent] if order.origin == "EXPIRY" else order
            if order.can_rest:
                if order.status == "FILLED":
                    if order.execution == "ALO":  # already reported above
                        continue
                elif oid + "~ioc" in state.orders or order.reason in ("USER", "MANUAL_CANCEL"):
                    continue
            filled = order.filled + (original.filled if original is not order else 0)
            if not filled or not original.primary_entry(state.plan) or state.plan.exit_reason:
                continue
            taker = order.filled if order.execution == "IOC" else Decimal(0)
            if original.execution == "GTC":
                # A crossing GTC can be followed by maker prints and an IOC child.
                for row in reversed(state.fills):
                    if row["time_ms"] < original.accepted_ms:
                        break
                    if row["order_id"] == original.order_id and row["role"] == "taker":
                        taker += row["qty"]
            output.append(dict(
                reason="ENTRY_RESULT", at_ms=now, order_id=original.order_id,
                filled=format(filled, "f"), requested=format(original.qty, "f"),
                taker=format(taker, "f"),
            ))

        live = {}
        for order in state.live():
            if not order.can_rest or order.status not in ("RESTING", "PARTIAL"):
                continue
            oid = order.order_id
            # A price approach followed by a retreat is not execution feedback.
            # Actual partial and final fills were handled above.
            if working_target(state, order):
                continue
            if review and order.reduce_only and order.filled:
                # The residual was already included in the post-fill review.
                # Do not arm a second stall/near-miss timer for these prints.
                continue
            if order.filled and order.primary_entry(state.plan):
                # The engine owns this deadline and the subsequent cancel.
                # A near miss or a stall must not race the completion order.
                continue
            expires = None if order.position_bound else order.accepted_ms + order.ttl
            if order.reason == "QUEUE_PAUSED" or (expires is not None and expires <= now):
                continue
            t = live[oid] = self._tracks.get(oid) or _Track()
            if order.filled and (oid in fills or t.last_fill_ms is None):
                # Also support attaching to a ledger with an existing partial.
                last = now if oid in fills else None
                if last is None:
                    last = next(r["time_ms"] for r in reversed(state.fills) if r["order_id"] == oid)
                t.last_fill_ms = last
                t.reset_quotes()
                if oid in fills and not t.missed:
                    t.near.append([last, format(order.limit_px, "f")])
                due = last + self.stall_ms
                t.due_ms = due if not t.stalled and (expires is None or due < expires) else None
            if interrupted or state.frozen or oid in state.receipts:
                t.reset_quotes()
            elif not t.missed:
                miss = self._quote(t, order, state)
                if miss:
                    output.append(miss)
                    t.missed = True
                    t.reset_quotes()
                    # This same unfilled remainder has already been reported.
                    t.due_ms = None
            if t.due_ms is not None and t.due_ms <= now:
                t.due_ms = None
                if "Trade" not in state.gaps and not state.frozen and oid not in state.receipts:
                    t.stalled = True
                    output.append(_notice(order, now, "ALO_STALLED", last_fill_ms=t.last_fill_ms))
        self._tracks = live
        return output

    def _quote(self, t, order, state):
        stamp = state.book_ms
        # A fresh book can overwrite its predecessor's stale timer in the
        # same millisecond. Do not require a GAP receipt to break the trail.
        prior = max(t.book_ms, t.last_fill_ms if t.last_fill_ms is not None else -1)
        if state.now - prior > state.config.stale_ms:
            t.reset_quotes()
        if not state.fresh("Book"):
            # An intervening print can consume the quote. Wait for fresh depth.
            return
        if stamp <= max(prior, order.accepted_ms) or stamp > state.now:
            return
        t.book_ms = stamp
        levels = state.book.asks if order.side > 0 else state.book.bids
        px = next((price for price, qty in levels if qty > 0), None)
        limit, side = order.limit_px, order.side
        if px is None or (px - limit) * side < 0:
            t.reset_quotes()
            return
        while t.near and state.now - t.near[0][0] > self.near_window_ms:
            t.near.pop(0)
        distance = (px - limit) * side * 10000
        if distance <= self.near_bps * limit:
            while t.near and (px - Decimal(t.near[-1][1])) * side <= 0:
                t.near.pop()
            t.near.append([stamp, format(px, "f")])
        if not t.near or distance < self.away_bps * limit:
            t.away_ms = None
        elif t.away_ms is None:
            t.away_ms = stamp
        else:
            closest_ms, closest_px = t.near[0]
            return _notice(
                order,
                state.now,
                "ALO_NEAR_MISS",
                closest_ms=closest_ms,
                closest_px=closest_px,
                current_ms=stamp,
                current_px=format(px, "f"),
                away_since_ms=t.away_ms,
            )
