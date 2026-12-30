"""Bounded, read-only alternatives for *filled* discretionary paper exits.

The live actor supplies accepted HL facts before it thins the flat-account
journal. A branch has its own reducer, depth, queue, timers and cash. There is
no transport, authorization, wake or database handle here. A restart breaks
continuity: checkpoint only the labels needed to report the missing samples.
"""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal, localcontext

from fly import diagnostics, engine
from fly.market.sources.funding import HOUR
from fly.matching import match_ioc, remove_order
from fly.model import Event, check
from fly.precision import CONTEXT, ZERO

MINUTE = 60_000
# Resource limits for measurement only. Never reject a trading action.
MAX_BRANCHES = 32
MAX_AGE = 30 * 24 * HOUR
FUNDING_GRACE = 90_000
USD = Decimal("0.000000000001")


def _money(value):
    return format(value.quantize(USD), "f")


def _source(state, order):
    if order.origin == "EXPIRY":
        order = state.orders[order.parent]
    return order.command_id if order.origin in ("AI", "REPLACE") and order.reduce_only else None


def _targets(at, opened, minutes):
    targets = {"15m": at + 15 * MINUTE, "1h": at + HOUR}
    if type(minutes) is int and minutes > 0:
        end = opened + minutes * MINUTE
        if at < end <= at + MAX_AGE:
            targets["plan"] = end
    return targets


def _carry(before, exit_at, role, payments):
    """Unreleased entry fees and funding of the pre-exit inventory.

    Funding belongs to the size at the hourly boundary. A subsequent
    reduction releases that fraction, additions do not dilute the total.
    Makers precede settlement, takers follow it (execution v2).
    """
    plan = before.plan
    fills = [f for f in before.fills if f["plan_id"] == plan.plan_id]
    if not fills or plan.plan_id == before.seed_plan:
        return None
    first = (plan.started_ms // HOUR + 1) * HOUR
    if plan.started_ms % HOUR == 0 and fills[0]["role"] == "maker":
        first = plan.started_ms
    end = exit_at - int(role == "maker")
    entries = iter(range(first, end + 1, HOUR))
    due = next(entries, None)
    held = paid = ZERO
    missing = {}
    for fill in [*fills, None]:
        while due is not None and (
            fill is None or due < fill["time_ms"] or (due == fill["time_ms"] and fill["role"] == "taker")
        ):
            if due not in payments:
                missing[due] = -held * plan.side
            else:
                paid -= held * payments[due] * plan.side
            due = next(entries, None)
        if fill is not None:
            size = fill["qty"] * fill["side"] * plan.side
            if size < 0:
                fraction = (held + size) / held
                paid *= fraction
                for hour in missing:
                    missing[hour] *= fraction
            held += size
    return paid - plan.entry_fees_left, missing


def _ambiguous_funding(records, now):
    """A same-ms maker after a punctual receipt breaks the usual replay ordering."""
    if now % HOUR:
        return False
    seen = False
    for row in records:
        if row["kind"] == "FUNDING" and row["settlement_ms"] == now:
            seen = True
        elif seen and row["kind"] == "FILL" and row["role"] == "maker":
            return True
    return False


def _fork(before, cid):
    """Retain preceding reduce orders including TP and their real FIFO ages."""
    # Copy only open inventory. Prior rounds, prints, receipts and unrelated
    # history must never be copied into every observational branch.
    active = {o.order_id: o for o in before.live()}
    s = deepcopy(
        replace(
            before,
            orders=active,
            fills=[],
            rounds=[],
            costs=[],
            funding=[],
            identities={},
            daily={},
            seed_plan=before.plan.plan_id,
            seed_qty=before.account.qty,
        )
    )
    for oid, order in list(s.orders.items()):
        if not order.reduce_only or _source(before, order) == cid:
            remove_order(s.queues, order)
            del s.orders[oid]
    s.timers = {k: t for k, t in s.timers.items() if t[3] in ("GUARD", "STALE") or t[2] in s.orders}
    return s


def _step(s, now, facts, sample=None):
    """Same order as engine.step_group. Feed already deduplicated the events.

    This private state has a single owner. Do not deepcopy it or retain raw
    high-frequency identities on every book tick.
    """
    if not facts and all(t[0] > now for t in s.timers.values()):
        s.now = now
        return
    reducer = engine.Reducer(s)
    while s.timers and min(s.timers.values())[0] < now:
        s.now = min(s.timers.values())[0]
        reducer.drain()
        if not s.account.qty:
            break
    if s.account.qty:
        s.now = now
    for _, kind, payload, stamp in facts:
        if not s.account.qty:
            break
        if kind == "FundingSettled":
            at = payload["settlement_ms"]
            if not s.plan or at < s.plan.started_ms or any(f["settlement_ms"] == at for f in s.funding):
                continue
        reducer.handle(Event("observation", s.seq + 1, now, kind, payload, stamp))
        if sample and kind == "Mark" and s.account.qty:
            sample.mark()
        s.identities.clear()
    if s.account.qty:
        reducer.drain()
    if s.frozen or any(
        r["kind"] in ("GAP", "CONFLICT", "BAD_BOOK", "OUT_OF_ORDER") for r in reducer.log
    ):
        return "DATA_GAP"
    if _ambiguous_funding(reducer.log, now) or any(f["side"] * s.seed_qty > 0 for f in s.fills):
        return "AMBIGUOUS_ORDER"


def _unit_exit(s, size):
    """Signed cash per BTC for an exit, before entry cost and funding.

    Prior protected reductions are allocated pro rata. Only the outstanding
    portion of this sample consumes displayed depth in the hypothetical exit.
    """
    initial = abs(s.seed_qty)
    direction = 1 if s.seed_qty > 0 else -1
    settled = sum((direction * f["px"] * f["qty"] - f["fee"] for f in s.fills), ZERO)
    if not s.account.qty:
        return settled / initial
    if not s.fresh("Book") or not s.fresh("Mark"):
        return None
    remaining = size * abs(s.account.qty) / initial
    levels = s.book.bids if direction > 0 else s.book.asks
    trades = match_ioc(s.book, -direction, remaining, levels[-1][0], consume=False)
    if sum((q for _, q in trades), ZERO) < remaining:
        return None
    value = sum((px * q for px, q in trades), ZERO)
    return settled / initial + value * (direction - s.config.taker_rate) / size


def _unavailable(label, reason):
    return dict(label, reason=reason, actual_usd=None, hold_usd=None, delta_usd=None, adverse_usd=None)


def _labels(info, fills, targets):
    for name, due in targets.items():
        for f in fills:
            yield dict(
                info,
                order_id=f["order_id"],
                fill_id=f["fill_id"],
                qty_btc=str(f["qty"]),
                exit_px=str(f["px"]),
                horizon=name,
                due_ms=due,
            )


class _Observation:
    __slots__ = (
        "fills",
        "size",
        "before_qty",
        "side",
        "at",
        "until",
        "info",
        "payments",
        "carry",
        "adverse",
        "pending",
        "closed",
        "hold",
    )

    def __init__(self, before, fills, meta, now, funding):
        self.fills = fills
        self.size = sum((r["qty"] for r in fills), ZERO)
        self.before_qty = abs(before.account.qty)
        self.side = before.plan.side
        self.at = now
        self.until = _targets(now, before.plan.started_ms, meta["horizon_min"])
        self.info = dict(
            meta,
            exit_ms=now,
            opened_ms=before.plan.started_ms,
            plan_id=before.plan.plan_id,
            stop_px=str(before.plan.stop),
        )
        self.payments = {
            row["settlement_ms"]: Decimal(row["oracle_px"]) * Decimal(row["rate"])
            for row in funding
            if row["settlement_ms"] >= before.plan.started_ms
        }
        self.carry = _carry(before, now, fills[0]["role"], self.payments)
        self.adverse = {f["fill_id"]: ZERO for f in fills}
        self.pending = {}
        self.closed = None
        self.hold = None

    def checkpoint(self):
        parts = [{key: f[key] for key in ("fill_id", "order_id", "qty", "px")} for f in self.fills]
        return dict(info=self.info, fills=parts, targets=self.until.copy())

    def labels(self):
        return _labels(self.info, self.fills, self.until)

    def cancel(self, reason, out):
        out.extend(_unavailable(label, reason) for label in self.labels())
        self.until.clear()

    def _break_path(self, reason, out):
        # Later gaps do not spoil already locked depth/price. Those horizons
        # can still receive the settlement that was pending at their cutoff.
        out.extend(_unavailable(r, reason) for r in self.labels() if r["horizon"] not in self.pending)
        self.until = {k: due for k, due in self.until.items() if k in self.pending}

    def mark(self):
        s = self.hold
        fraction = abs(s.account.qty) / self.before_qty
        for f in self.fills:
            key = f["fill_id"]
            self.adverse[key] = max(
                self.adverse[key], (f["px"] - s.mark) * self.side * f["qty"] * fraction
            )

    def _sample(self):
        s = self.hold
        if not s.account.qty:
            self.closed = s.fills[-1]["time_ms"]

    def _funding(self, due):
        s = self.hold
        start = (self.at // HOUR + 1) * HOUR
        if self.at % HOUR == 0 and self.fills[0]["role"] == "maker":
            start = self.at
        total = ZERO
        end = min(due, self.closed) if self.closed is not None else due
        for hour in range(start, end + 1, HOUR):
            qty = s.seed_qty
            for f in s.fills:
                if f["time_ms"] < hour or (f["time_ms"] == hour and f["role"] == "maker"):
                    qty += f["side"] * f["qty"]
            if qty:
                if hour not in self.payments:
                    return None
                total -= qty * self.payments[hour]
        return total / self.before_qty

    def _resolve(self, name, now, out):
        due = self.until[name]
        if name not in self.pending:
            status = "DEPTH"
            if self.closed is not None:
                last = self.hold.orders[self.hold.fills[-1]["order_id"]]
                status = last.usage if last.origin == "GUARD" else "RESTING_EXIT"
            self.pending[name] = (
                _unit_exit(self.hold, self.size),
                dict(self.adverse),
                self.closed,
                self.hold.book_ms if self.closed is None else None,
                status,
            )
        price, adverse, closed, book_ms, status = self.pending[name]
        carry, missing = self.carry
        for hour, exposure in missing.items():
            if hour not in self.payments:
                carry = None
                break
            carry += exposure * self.payments[hour]
        funding = self._funding(due) if carry is not None else None
        if price is not None and funding is None and now < due + FUNDING_GRACE:
            return
        for label, f in zip((r for r in self.labels() if r["horizon"] == name), self.fills):
            if price is None or funding is None:
                out.append(
                    _unavailable(label, "INSUFFICIENT_DEPTH" if price is None else "MISSING_FUNDING")
                )
                continue
            qty = f["qty"]
            actual = f["realized"] - f["fee"] + carry * qty / self.before_qty
            delta = qty * (self.side * f["px"] - price - funding) - f["fee"]
            out.append(
                dict(
                    label,
                    reason=None,
                    actual_usd=_money(actual),
                    hold_usd=_money(actual - delta),
                    delta_usd=_money(delta),
                    adverse_usd=_money(adverse[f["fill_id"]]),
                    hold_closed_ms=closed,
                    hold_result=status,
                    quote_ms=book_ms,
                    extra_funding_usd=_money(qty * funding),
                )
            )
        del self.until[name]
        del self.pending[name]

    def advance(self, now, facts, out):
        # A late funding receipt can settle a frozen price, never change it.
        for _, kind, p, _ in facts:
            if kind == "FundingSettled":
                self.payments[p["settlement_ms"]] = Decimal(p["oracle_px"]) * Decimal(p["rate"])
        # Materialize the earlier cut BEFORE processing any later price.
        for due in sorted(set(self.until.values())):
            if due >= now:
                break
            if self.closed is None and self.hold.now < due:
                reason = _step(self.hold, due, ())
                if reason:
                    return self._break_path(reason, out)
                self._sample()
            for key, at in list(self.until.items()):
                if at == due:
                    self._resolve(key, now, out)
        if not self.until or len(self.pending) == len(self.until):
            return
        if self.closed is None and self.hold.now < now:
            reason = _step(self.hold, now, facts, self)
            if reason:
                return self._break_path(reason, out)
            self._sample()
        for key, at in list(self.until.items()):
            if at == now:
                self._resolve(key, now, out)


class ExitTracker:
    """Each accepted exit contributes only quantities that actually filled."""

    def __init__(self):
        self.active = []
        self.orders = {}
        self.preempted = {}
        self.results = []

    def script_checkpoint(self):
        """Only deterministic scripts resume at an uninterrupted market cursor.

        The Store codec permits data and typed ledger objects only. Preserve
        the current queue state in the single replaceable offline checkpoint.
        """
        return dict(
            orders=self.orders,
            preempted=self.preempted,
            active=[{k: getattr(case, k) for k in _Observation.__slots__} for case in self.active],
        )

    def restore_script(self, data):
        self.orders = data["orders"]
        self.preempted = data["preempted"]
        for fields in data["active"]:
            check(fields.keys() == set(_Observation.__slots__), "INVALID_EXIT_OBSERVATION")
            case = _Observation.__new__(_Observation)
            for k in _Observation.__slots__:
                setattr(case, k, fields[k])
            self.active.append(case)

    def checkpoint(self):
        # No second order book on disk. Crossing a process boundary always
        # invalidates the live branch, even if the original account is flat.
        return [sample.checkpoint() for sample in self.active]

    def interrupt(self, saved, log, now):
        self.active.clear()
        self.orders.clear()
        self.preempted.clear()
        self.results = [
            _unavailable(label, "OBSERVATION_INTERRUPTED")
            for sample in saved
            for label in _labels(**sample)
        ]
        self.flush(log, now)

    def flush(self, log, now):
        if self.results:
            log["exit_observations"] = [dict(row, resolved_ms=now) for row in self.results]
            self.results = []

    def advance(self, now, facts):
        # Runs even for groups that the flat-account journal will skip.
        if not self.active and not self.preempted:
            return
        with localcontext(CONTEXT):
            for cid, fork in list(self.preempted.items()):
                if fork is None:
                    continue
                try:
                    if _step(fork, now, facts):
                        self.preempted[cid] = None
                except Exception as exc:
                    self.preempted[cid] = None
                    diagnostics.failure("EXIT_PROBE_FAILED", exc, time_ms=now)
            for sample in self.active:
                try:
                    sample.advance(now, facts, self.results)
                except Exception as exc:
                    sample.cancel("OBSERVATION_ERROR", self.results)
                    diagnostics.failure("EXIT_PROBE_FAILED", exc, time_ms=now)
            self.active = [sample for sample in self.active if sample.until]

    def record(self, before, state, facts, records, result, opening, style_hash):
        """Observe an already reduced paper batch. Failures never gate execution."""
        try:
            with localcontext(CONTEXT):
                self._record(before, state, facts, records, result, opening, style_hash)
        except Exception as exc:
            diagnostics.failure("EXIT_PROBE_FAILED", exc, time_ms=state.now)

    def _record(self, before, state, facts, records, result, opening, style_hash):
        if not before or not before.plan or not before.account.qty:
            return
        now = state.now
        if result and result["outcome"] == "APPROVED" and result["action"] in ("REDUCE", "CLOSE"):
            cid = result["command_id"]
            entry = opening["notes"] if opening and opening["plan_id"] == before.plan.plan_id else {}
            self.orders[cid] = dict(
                command_id=cid,
                action=result["action"],
                style_hash=style_hash,
                why=(result.get("notes") or {}).get("why"),
                opening_why=entry.get("why"),
                basis_tf=entry.get("basis_tf"),
                horizon_min=entry.get("horizon_min"),
            )
            # A full IOC revokes TP before arrival. Preserve the original
            # queue from *before approval*, including during cancel latency.
            if any(
                o.usage == "IMMEDIATE_CLOSE" and o.command_id == cid for o in state.orders.values()
            ) and any(o.reduce_only for o in before.live()):
                fork = _fork(before, cid)
                self.preempted[cid] = None if _step(fork, now, facts) else fork

        fills = [r for r in records if r["kind"] == "FILL"]
        groups = {}
        for f in fills:
            cid = _source(state, state.orders[f["order_id"]])
            if cid in self.orders:
                groups.setdefault(cid, []).append(f)
        for cid, rows in groups.items():
            sample = _Observation(before, rows, self.orders[cid], now, state.funding)
            reason = None
            if (
                len(rows) != len(fills)
                or len({f["role"] for f in rows}) != 1
                or _ambiguous_funding(records, now)
            ):
                reason = "AMBIGUOUS_ORDER"
            elif (
                before.plan.uncertain
                or before.plan.exit_reason
                or before.gaps
                or before.frozen
                or before.receipts
            ):
                reason = "UNCERTAIN"
            elif sample.carry is None:
                reason = "UNKNOWN_ENTRY"
            elif len(self.active) >= MAX_BRANCHES:
                reason = "OBSERVATION_CAPACITY"
            elif cid in self.preempted:
                sample.hold = self.preempted.pop(cid)
                if (
                    sample.hold is None
                    or sample.hold.fills
                    or sample.hold.seed_qty != before.account.qty
                ):
                    reason = "AMBIGUOUS_ORDER"
            else:
                sample.hold = _fork(before, cid)
                reason = _step(sample.hold, now, facts)
            if not reason and sample.hold.fills:
                reason = "AMBIGUOUS_ORDER"
            if reason:
                sample.cancel(reason, self.results)
            else:
                sample.mark()
                self.active.append(sample)

        if self.orders:
            live = {_source(state, order) for order in state.live()}
            for cid in self.orders.keys() - live:
                self.orders.pop(cid)
                self.preempted.pop(cid, None)
