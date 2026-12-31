"""Join self-reports to their own simulated executions. Never authorize a trade."""

from collections import defaultdict
from decimal import Decimal, localcontext

from fly.precision import CONTEXT, ZERO


MIN_CLOSED_ROUNDS = 5
MIN_APPLIED_ROUNDS = 3


def confirmed_stats(brief):
    """Project clean outcomes for the model without rewriting accounting or saved history."""
    stats = brief["stats"]
    if not stats.get("uncertain"):
        return stats
    nets = [
        Decimal(row["net_usd"])
        for row in brief["rounds"]
        if row["closed_ms"] is not None and not row["uncertain"] and not row["seeded"]
    ]
    # Whole-window equity, drawdown and costs cannot be apportioned from
    # round totals (cross-window positions and late settlements are possible).
    with localcontext(CONTEXT):
        return dict(
            stats,
            closed=len(nets),
            wins=sum(n > 0 for n in nets),
            losses=sum(n < 0 for n in nets),
            net_closed_usd=format(sum(nets, ZERO), "f") if nets else None,
            equity_change_usd=None,
            max_drawdown_pct=None,
            fees_usd=None,
            funding_usd=None,
        )


def _fills(state):
    """Expiry IOCs carry the old decision. A replacement carries a new decision."""
    ordered, filled, plans = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), {}
    trims = set()
    for order in state.orders.values():
        # Each IOC retry requests only the residual. The first request is
        # the full quantity left when this authorization began executing.
        trim = order.usage == "DEFENSIVE_TRIM"
        if order.origin in ("AI", "REPLACE") or (trim and order.decision_id not in trims):
            ordered[order.decision_id] += order.original_target_qty or order.qty
            plans[order.decision_id] = order.plan_id
            if trim:
                trims.add(order.decision_id)
    for fill in state.fills:
        order = state.orders[fill["order_id"]]
        if order.origin in ("AI", "REPLACE", "EXPIRY") or order.usage == "DEFENSIVE_TRIM":
            filled[order.decision_id] += fill["qty"]
    return ordered, filled, plans


def adoption(state, rows, rounds, style_hash, *, start, aborted=()):
    """Count each accepted decision once, independent of execution legs and fill count."""
    ordered, filled, plans = _fills(state)
    phases = {r["plan_id"]: r for r in rounds}
    clean = {
        pid
        for pid, r in phases.items()
        if r["closed_ms"] is not None
        and not (r["cross_window"] or r["seeded"] or r["uncertain"])
        and r["style_hash"] == style_hash
    }
    eligible = {
        row["command_id"]: row
        for row in rows
        if row["outcome"] in ("APPROVED", "ACCEPTED") and row["style_hash"] == style_hash
    }
    # The first fill can be in this window even when the order (or its snapshot)
    # is older. Never assign those results to a review that wasn't in effect.
    foreign = {
        plans[cid]
        for cid in filled
        if cid in plans
        and plans[cid] in phases
        and (cid not in eligible or eligible[cid]["issued_ms"] < start)
    }
    counts = dict(
        applicable=0,
        applied=0,
        skipped=0,
        not_applicable=0,
        unknown=0,
        applied_wait=0,
        applied_cancel=0,
        applied_unfilled=0,
        applied_filled=0,
        applied_partial=0,
        applied_closed_rounds=0,
        foreign_rounds=len(foreign),
    )
    examples, observed = [], set()
    for cid, row in eligible.items():
        notes = row.get("notes") or {}
        use, action = notes.get("style_use"), row["action"]
        if use not in ("APPLIED", "SKIPPED"):
            counts["not_applicable" if use == "NA" else "unknown"] += 1
            continue
        counts["applicable"] += 1
        counts[use.lower()] += 1
        pid = plans.get(cid)
        if action in ("WAIT", "CANCEL", "PROTECT") or (action == "MANAGE" and cid not in ordered):
            status = action
            if action == "MANAGE" and cid in aborted:
                status = "ABORTED"
            elif action == "MANAGE" and state.plan and state.plan.adjustment:
                if cid == state.plan.adjustment["command"]["command_id"]:
                    status = "PENDING"
            if action in ("PROTECT", "MANAGE"):
                pid = (row.get("holding") or {}).get("plan_id")
                counts.setdefault("applied_" + status.lower(), 0)
        elif not filled.get(cid):
            status = "UNFILLED"
        else:
            status = "PARTIAL" if filled[cid] < ordered[cid] else "FILLED"
        if use == "APPLIED":
            counts["applied_" + status.lower()] += 1
            if status == "PARTIAL":
                counts["applied_filled"] += 1
            if status in ("PARTIAL", "FILLED") and pid in clean and pid not in foreign:
                observed.add(pid)
        examples.append(
            dict(
                command_id=cid,
                plan_id=pid,
                at_ms=row["at_ms"],
                action=action,
                style_use=use,
                status=status,
                filled_btc=filled.get(cid, ZERO),
                why=notes.get("why"),
                plan_state=notes.get("plan_state"),
            )
        )
    counts["applied_closed_rounds"] = len(observed)
    return counts, examples


def holding_cases(rows, style_hash, pairs):
    """Show how the most recent hold changed, without counting it as multiple rounds."""
    matched = {p["command_id"] for p in pairs if p["reason"] is None}
    examples = {}
    latest_hold = earliest_hold = None
    for row in reversed(rows):
        if (
            row["outcome"] not in ("APPROVED", "ACCEPTED")
            or row["style_hash"] != style_hash
            or not row.get("holding")
        ):
            continue
        notes = row.get("notes") or {}
        action, status = row["action"], notes.get("plan_state")
        paired = row["command_id"] in matched
        if action == "WAIT":
            if latest_hold is None:
                latest_hold = row
            if row["holding"]["plan_id"] == latest_hold["holding"]["plan_id"]:
                earliest_hold = row
        key = (action, status, paired)
        if key not in examples:
            examples[key] = row

    def card(row):
        notes = row.get("notes") or {}
        return dict(
            row["holding"],
            command_id=row["command_id"],
            issued_ms=row["issued_ms"],
            actions=row.get("actions"),
            plan_state=notes.get("plan_state"),
            action=row["action"],
            style_use=notes.get("style_use"),
            why=notes.get("why"),
            review=notes.get("review"),
        )

    # Keep the decision-time evidence distinct from later fills and PnL.
    ranked = sorted(
        map(card, examples.values()),
        key=lambda x: (
            x["action"] == "WAIT" and x["plan_state"] == "invalid",
            x["command_id"] in matched,
            x["plan_state"] == "unknown",
            x["issued_ms"],
        ),
        reverse=True,
    )
    if earliest_hold is not None and not any(
        item["command_id"] == earliest_hold["command_id"] for item in ranked
    ):
        ranked.insert(1, card(earliest_hold))
    return ranked


def pair_summary(pairs, style_hash):
    """Do not treat an unavailable comparison as zero, or sum overlapping alternatives."""
    selected = [p for p in pairs if p["style_hash"] == style_hash]
    deltas = [p["delta_usd"] for p in selected if p["reason"] is None]
    return dict(
        matched=len(deltas),
        unavailable=len(selected) - len(deltas),
        better=sum(value > 0 for value in deltas),
        worse=sum(value < 0 for value in deltas),
        equal=sum(value == 0 for value in deltas),
    )


def window_issue(brief):
    """Apply the same eligibility checks to a saved baseline and to a new window."""
    stats, rows, versions = brief["stats"], brief["rounds"], brief["versions"]
    if brief.get("preview") or stats.get("partial", True):
        return "INCOMPLETE_WINDOW"
    if not stats.get("closed") or not rows:
        return "NO_CLOSED_ROUNDS"
    if not stats.get("style_observations") or "adoption" not in stats:
        return "NO_EVIDENCE"
    if len(versions) != 1 or versions[0].get("style_hash") != brief.get("style_hash"):
        return "MIXED_VERSIONS"
    if stats.get("missing_funding_rounds"):
        return "MISSING_FUNDING"
    if stats.get("equity_change_usd") is None or stats.get("uncertain"):
        return "UNCERTAIN_LEDGER"
    if (
        len(rows) != stats["closed"]
        or stats["adoption"].get("foreign_rounds", 1)
        or any(
            r.get("closed_ms") is None
            or r.get("seeded")
            or r.get("uncertain")
            or r.get("cross_window", True)
            or r.get("style_hash") != brief["style_hash"]
            for r in rows
        )
    ):
        return "INCOMPLETE_ROUNDS"
    # A payment applied now to a previously closed plan changes window equity
    # without belonging to the rounds being compared.
    if Decimal(stats["equity_change_usd"]) != Decimal(stats["net_closed_usd"]):
        return "OTHER_CASH_FLOWS"
    return None


def comparison_issue(brief, previous):
    """Eligibility is descriptive only. No causal or statistical conclusion follows."""
    if issue := window_issue(brief):
        return issue
    if not previous or not previous.get("version") or not previous.get("baseline"):
        return "NO_BASELINE"
    if baseline_issue := previous.get("baseline_issue", "NO_EVIDENCE"):
        return "BASELINE_" + baseline_issue
    mode = (brief.get("schedule") or {}).get("mode", "fixed")
    duration = previous.get("duration_ms")
    if (
        previous.get("mode", "fixed") != mode
        or type(duration) is not int
        or duration <= 0
        or (mode != "hybrid" and duration != brief["end_ms"] - brief["start_ms"])
    ):
        return "PERIOD_CHANGED"
    prior = previous["version"]
    if any(
        prior.get(k) != brief["versions"][0].get(k)
        for k in ("model", "model_name", "thinking", "template_hash", "config_version")
    ):
        return "SETTINGS_CHANGED"
    event = brief.get("activation") or {}
    if (
        event.get("id") != previous["id"]
        or event.get("action") != previous["action"]
        or event.get("end_ms") != brief["start_ms"]
        or event.get("before") != prior.get("style_hash")
        or event.get("after") != brief["style_hash"]
        or (previous["action"] == "TRY" and previous["guidance"] != brief["current_style"])
    ):
        return "REVIEW_NOT_ACTIVATED"
    applied = brief["stats"]["adoption"].get("applied_closed_rounds")
    if not applied:
        return "NO_APPLIED_TRADE"
    # Retain specific integrity and activation failures before checking sample size.
    if brief["stats"]["closed"] < MIN_CLOSED_ROUNDS:
        return "TOO_FEW_CLOSED_ROUNDS"
    if previous["baseline"].get("closed", 0) < MIN_CLOSED_ROUNDS:
        return "BASELINE_TOO_FEW_CLOSED_ROUNDS"
    if applied < MIN_APPLIED_ROUNDS:
        return "TOO_FEW_APPLIED_ROUNDS"
    return None
