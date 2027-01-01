"""Offline account comparison on a full paper journal. No synthetic exit at the cut."""

from decimal import localcontext

from fly import diagnostics
from fly.model import check, integer
from fly.precision import CONTEXT, ZERO
from fly.review.brief import DAY, _period_returns, _value
from fly.review.counterfactual import funding_complete
from fly.runtime.totals import _text


def _ratio(value):
    return _text(round(value, 6))


def _rounds(state, starts, start, end):
    """Settlement and data quality are independent dimensions of the same round."""
    selected = [r for r in state.rounds if start <= r["closed_ms"] < end]
    closed = len(selected)
    if state.plan and state.plan.started_ms is not None:
        selected.append(dict(plan_id=state.plan.plan_id, opened_ms=state.plan.started_ms,
                             closed_ms=None, uncertain=state.plan.uncertain))
    roles = {}
    for fill in state.fills:
        roles.setdefault(fill["plan_id"], fill["role"])
    known = {r["settlement_ms"] for r in state.funding}
    quality = dict(cross_window=0, seeded=0, uncertain=0, missing_funding=0, missing_baseline=0)
    comparable = []
    opened = []
    for row in selected:
        pid = row["plan_id"]
        at, stop = row["opened_ms"], row["closed_ms"]
        if at >= start and pid != state.seed_plan:
            opened.append(at)
        problems = dict(
            cross_window=at < start,
            seeded=pid == state.seed_plan,
            uncertain=row["uncertain"],
            missing_funding=not funding_complete(
                at, end - 1 if stop is None else stop, roles.get(pid), known
            ),
            missing_baseline=starts.get(pid, ZERO) <= 0,
        )
        for issue, present in problems.items():
            quality[issue] += int(present)
        if stop is not None and not any(problems.values()):
            comparable.append((row["net"], starts[pid]))

    gains = sum((net for net, _ in comparable if net > 0), ZERO)
    lost = sum((-net for net, _ in comparable if net < 0), ZERO)
    returns = [100 * net / base for net, base in comparable]
    summary = dict(
        opened=len(opened), closed=closed, unclosed=len(selected) - closed,
        comparable=len(comparable), excluded_closed=closed - len(comparable), **quality,
        wins=sum(r > 0 for r in returns), losses=sum(r < 0 for r in returns),
        flat=returns.count(ZERO), gains_usd=_text(gains), lost_usd=_text(lost),
        pf=_ratio(gains / lost) if lost else None,
        pf_reason=None if lost else ("NO_LOSSES" if comparable else "NO_COMPARABLE_ROUNDS"),
        mean_return_pct=_ratio(sum(returns, ZERO) / len(returns)) if returns else None,
    )
    return summary, {at // DAY for at in opened}


def summarize(store, *, start_ms, end_ms):
    """Report [start_ms, end_ms) as known at the time, in USD and percentage points.

    Equity includes open inventory, partial exits and all ledger postings in the
    window. PF and mean returns use only complete, comparable round trips. Flags
    may overlap. A partial window never counts as a full UTC observation day.
    """
    check(integer(start_ms) < integer(end_ms), "INVALID_BASELINE_WINDOW")
    state = before = first = through = None
    initial = peak = None
    drawdown = ZERO
    starts, observed, incomplete = {}, set(), set()
    logs = iter(store.decision_log()) if store.session_mode else iter(())
    head = next(logs, None)
    since = start_ms
    with localcontext(CONTEXT), diagnostics.quiet():
        for batch, group in enumerate(store.history(checked=True), 1):
            now = group[0].recv_ms
            log = {}
            if head and head[0] == batch:
                log = head[1]
                head = next(logs, None)
            transition = log.get("transition", {})
            interrupted = transition.get("kind") in ("RESUME", "STALL")
            if interrupted:
                now = max(now, transition["at_ms"])
            if now >= end_ms:
                break
            if first is None:
                first = now
                since = max(since, first)
            if state and state.now >= start_ms and state.now // DAY != now // DAY:
                day = state.now // DAY
                if _value(state, (day + 1) * DAY - 1) is None:
                    incomplete.add(day)
            through = batch
            previous = state
            state, records = store.replay_committed(previous, batch, group)
            if state.plan:
                starts[state.plan.plan_id] = state.plan.start_equity
            if now < start_ms:
                before = state
                continue
            if "strategy_changed" in log:
                since = now
            if previous is before:
                initial = _value(before, start_ms - 1) if before else state.account.initial_cash
                peak = initial
            equity = _value(state, now)
            if state.fresh("Mark"):
                observed.add(now // DAY)
            # A missing stream and its recovery can share a single reducer
            # batch. The final state alone would hide that interruption.
            for rec in records:
                if rec["kind"] == "GAP" and rec["time_ms"] >= start_ms:
                    incomplete.add(rec["time_ms"] // DAY)
            if interrupted or state.gaps or equity is None:
                incomplete.add(now // DAY)
            if equity is not None:
                peak = max(peak, equity) if peak is not None else equity
                if peak > 0:
                    drawdown = max(drawdown, 100 * (peak - equity) / peak)
        check(state is not None and state is not before, "EMPTY_BASELINE_WINDOW")
        store.check_replay_cut(through, state)

        a = state.account
        final = _value(state, end_ms - 1)
        change = final - initial if initial is not None and final is not None else None
        rounds, entries = _rounds(state, starts, start_ms, end_ms)
        fills = [f for f in state.fills if start_ms <= f["time_ms"] < end_ms]
        traded = {f["time_ms"] // DAY for f in fills}
        if final is None:
            incomplete.add(state.now // DAY)
        effective = {d for d in observed - incomplete if d * DAY >= max(first, start_ms)
                     and (d + 1) * DAY <= end_ms}
        expected_days = max(0, end_ms // DAY - (max(first, start_ms) + DAY - 1) // DAY)
        goals, returns = {}, {}
        if state.config.strategy == "aggressive":
            goals = {"7d": "20", "30d": "60"}
            if not rounds["uncertain"] and not rounds["missing_funding"]:
                for label, value in _period_returns(state, end_ms, since).items():
                    days, stop = int(label[:-1]), end_ms // DAY
                    if all(d in effective for d in range(stop - days, stop)):
                        returns[label] = _text(value)
        return dict(
            **rounds, fills=len(fills), start_ms=start_ms, end_ms=end_ms,
            start_equity_usd=_text(initial) if initial is not None else None,
            end_equity_usd=_text(final) if final is not None else None,
            equity_change_usd=_text(change) if change is not None else None,
            return_pct=_ratio(100 * change / initial) if change is not None and initial > 0 else None,
            max_drawdown_pct=_ratio(drawdown) if change is not None else None,
            fees_usd=_text(a.fees - (before.account.fees if before else ZERO)),
            funding_usd=_text(a.funding - (before.account.funding if before else ZERO)),
            observed_days=len(observed), effective_days=len(effective),
            zero_trade_days=len(effective - traded), zero_entry_days=len(effective - entries),
            period_returns_pct=returns, period_goals_pct=goals,
            incomplete=bool(incomplete or len(effective) < expected_days or change is None
                            or rounds["uncertain"] or rounds["missing_funding"]),
        )
