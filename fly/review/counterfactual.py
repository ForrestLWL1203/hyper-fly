"""Pair a reported exit with skipping it, using only the original paper inputs.

The comparison is a fixed, mechanical alternative. It cannot tell us how an
earlier prompt would have traded. Only the current receive group can start a
fork. There is at most one fork and it never writes to the paper store.
"""

from copy import deepcopy
from dataclasses import replace
from decimal import localcontext

from fly import engine
from fly.market.sources.funding import HOUR
from fly.precision import CONTEXT, ZERO


def _unsafe(records):
    # Compact replay restores duplicate identities from the journal. The
    # in-memory fork lacks that index, so never execute an ambiguous print.
    for row in records:
        if row["kind"] in ("GAP", "CONFLICT", "OUT_OF_ORDER", "BAD_BOOK", "DUPLICATE"):
            return True
    return False


def _without_commands(group):
    # A reply is still a clock cut. Keep facts at that millisecond ahead of
    # arrivals and cancels, including the old plan's attached take profit.
    return [
        replace(event, kind="Clock", payload={}) if event.kind == "Command" else event
        for event in group
    ]


def _filled(state, cid):
    for order in state.orders.values():
        if order.filled and order.reduce_only:
            parent = state.orders[order.parent] if order.origin == "EXPIRY" else order
            if parent.command_id == cid:
                return True
    return False


def funding_complete(start, end, role, known):
    # A v2 opening taker at the exact hour follows settlement in that batch.
    first = (start // HOUR + 1) * HOUR
    if start % HOUR == 0 and role == "maker":
        first = start
    return all(hour in known for hour in range(first, end + 1, HOUR))


def _settled(hold, count, actual, payments, known):
    """Replay late funding at the *fork's* size, never at the actual size."""
    start = actual["opened_ms"]
    end = max(actual["closed_ms"], hold.rounds[-1]["closed_ms"])
    if not funding_complete(start, end, hold.fills[0]["role"], known):
        return None
    reducer = engine.Reducer(deepcopy(hold))
    for row in payments[count:]:
        if start <= row["settlement_ms"] <= end:
            reducer.fund({key: row[key] for key in ("settlement_ms", "oracle_px", "rate")})
    return reducer.s.rounds[-1]["net"]


class ExitProbe:
    """Observe successive batches of one half-open review window."""

    def __init__(self, *, start_ms):
        self.start_ms = start_ms
        self._rows = []
        self._hold = None
        self._closed = {}

    def _stop(self, reason):
        self._rows[-1]["reason"] = reason
        self._hold = None

    def observe(self, old, state, group, records, result):
        candidate = (
            result
            and result.get("outcome") == "APPROVED"
            and result.get("action") in ("REDUCE", "CLOSE")
            and (result.get("notes") or {}).get("style_use") == "APPLIED"
        )
        if not candidate and self._hold is None:
            return
        commands = [e.payload for e in group if e.kind == "Command" and e.payload["action"] != "WAIT"]
        if self._hold is not None and commands:
            self._stop("ANOTHER_COMMAND")
        if candidate:
            cid = result["command_id"]
            plan = old.plan if old else None
            self._rows.append(
                dict(
                    command_id=cid,
                    plan_id=plan.plan_id if plan else None,
                    action=result["action"],
                    style_hash=result["style_hash"],
                    actual_usd=None,
                    hold_usd=None,
                    delta_usd=None,
                    reason="UNSETTLED",
                )
            )
            if (
                not plan
                or not old.account.qty
                or plan.plan_id == old.seed_plan
                or plan.started_ms is None
                or plan.started_ms < self.start_ms
                or result.get("snapshot_ms", state.now) < self.start_ms
            ):
                return self._stop("OUTSIDE_WINDOW")
            if (
                len(commands) != 1
                or commands[0]["command_id"] != cid
                or commands[0]["action"] != result["action"]
                or not any(r["kind"] == "APPROVED" and r["command_id"] == cid for r in records)
            ):
                return self._stop("COMMAND_MISMATCH")
            if plan.uncertain or old.gaps or old.frozen or old.receipts:
                return self._stop("UNCERTAIN")
            self._hold = old
        if self._hold is None:
            return
        if any(e.kind in ("ConfigChanged", "Control", "Receipt", "StrategyChanged") for e in group):
            return self._stop("INTERVENTION")
        if _unsafe(records) or state.frozen:
            return self._stop("UNCERTAIN")
        try:
            hold, log = engine.step_group(self._hold, _without_commands(group))
        except (ValueError, ArithmeticError):
            return self._stop("REPLAY_FAILED")
        if _unsafe(log) or hold.frozen:
            return self._stop("UNCERTAIN")
        if state.plan:
            # Same compact identity policy as Store. Ambiguous repeats are
            # detected on the actual side before applying them to this fork.
            hold.identities = {
                k: v
                for k, v in hold.identities.items()
                if not k.startswith(("event/", "book/", "trade/"))
            }
            self._hold = hold
            return
        row = self._rows[-1]
        if not _filled(state, row["command_id"]):
            return self._stop("UNFILLED")
        # LiveSession._facts keeps sparse quotes once the actual plan ends.
        # Never use the next group to infer when a hypothetical stop filled.
        if hold.plan:
            return self._stop("FLAT_FEED_TRUNCATED")
        pid = row["plan_id"]
        if any(
            not s.rounds or s.rounds[-1]["plan_id"] != pid or s.rounds[-1]["uncertain"]
            for s in (state, hold)
        ):
            return self._stop("UNCERTAIN")
        # Only closed fills are needed to settle a later payment. Release
        # order books and prior rounds instead of retaining a session per exit.
        closed = replace(
            hold,
            # This isolated round begins flat even if the session began with
            # inventory from a different, already closed plan.
            seed_plan="",
            seed_qty=ZERO,
            book=None,
            orders={},
            identities={},
            rounds=[hold.rounds[-1]],
            fills=[f for f in hold.fills if f["plan_id"] == pid],
            funding=[],
            costs=[],
        )
        self._closed[row["command_id"]] = closed, len(state.funding)
        self._stop(None)

    def finish(self, state):
        actual = {r["plan_id"]: r for r in state.rounds}
        known = {r["settlement_ms"] for r in state.funding}
        rows = deepcopy(self._rows)
        with localcontext(CONTEXT):
            for row in rows:
                if row["reason"]:
                    continue
                paid = actual[row["plan_id"]]["net"]
                alt = _settled(
                    *self._closed[row["command_id"]], actual[row["plan_id"]], state.funding, known
                )
                if alt is None:
                    row["reason"] = "MISSING_FUNDING"
                else:
                    row.update(actual_usd=paid, hold_usd=alt, delta_usd=paid - alt)
        return rows
