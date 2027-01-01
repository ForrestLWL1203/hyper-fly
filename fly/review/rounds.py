"""Whole-round evidence known at a review cut. Never infer an entry from current settings."""

from collections import defaultdict
from decimal import localcontext

from fly.decision.wire import ENTRY_REFERENCES, valid_entry_reference
from fly.ledger import round_prices
from fly.precision import CONTEXT, ZERO
from fly.state import State
from .opportunities import INTRADAY_LINES


def _entry_use(order, fills, terms):
    """Charge only the actual opening fills against the initial risk budget."""
    cap = terms["start_equity"] * terms["first_multiple"]
    stop = order.entry_stop * (1 - order.side * terms["stress_bps"] / 10000)
    notional = ZERO
    # Same stress convention as risk.assess. Rebates do not create room.
    used = terms["funding_reserve"]
    for f in fills:
        notional += f["px"] * f["qty"]
        downside = max(ZERO, order.side * (f["px"] - stop))
        used += max(ZERO, f["fee"]) + f["qty"] * (downside + stop * terms["taker_rate"])
    return dict(
        first_cap_usd=cap,
        first_used_pct=round(100 * notional / cap, 2),
        stress_used_pct=round(100 * used / order.entry_risk, 2),
    )


def _entry(orders, trades, openings):
    order = orders[0] if orders else None
    if not order or order.origin not in ("AI", "REPLACE") or order.action != "OPEN":
        order = None
    cid = order.command_id if order else None
    result = openings.get(cid, {})
    notes = result.get("notes") or {}
    context = {key: notes[key] for key in ENTRY_REFERENCES if valid_entry_reference(key, notes.get(key))}
    # The actual opening order retains its own protection after repricing,
    # tightening, closure, and restoration from an indexed review cut.
    if order and order.leverage is not None:
        context["leverage"] = order.leverage
    if order and order.entry_stop > 0:
        context.update(first_px=trades[0]["px"], initial_stop=order.entry_stop)
        if order.entry_risk > 0:
            # One intent can span passive fills and the authorized IOC remainder.
            # Don't count later additions or infer historical costs from today's config.
            first = [f for o, f in zip(orders, trades, strict=True)
                     if o.action == "OPEN" and o.intent_id == order.intent_id]
            context.update(
                planned_btc=order.qty,
                entry_btc=sum((f["qty"] for f in first), ZERO),
                gross_to_stop_usd=sum(
                    (max(ZERO, order.side * (f["px"] - order.entry_stop)) * f["qty"] for f in first), ZERO
                ),
                cap_usd=order.entry_risk,
            )
            if terms := result.get("entry_terms"):
                context.update(_entry_use(order, first, terms))
    for line in result.get("market", ()):
        if line.startswith("持有波幅USD "):
            context.setdefault("volatility", line)
        elif line.startswith(INTRADAY_LINES) and line != "已收ATR14美元 5m/15m/1h=缺/缺/缺":
            context.setdefault("intraday", []).append(line)
    return dict(
        entry_command_id=cid,
        entry_why=notes.get("why"),
        invalid_if=notes.get("invalid_if"),
        **({"entry_context": context} if context else {}),
        model=result.get("model"),
        model_name=result.get("model_name"),
        style_hash=result.get("style_hash"),
        template_hash=result.get("template_hash"),
        config_version=order.config_version if order else None,
    )


def _exit(reason, last):
    if reason != "FLAT":
        return reason
    if not last:
        return None
    if last.origin in ("TP", "TP_LADDER"):
        return "TP"
    if last.origin == "GUARD":
        return last.usage or None
    if last.origin in ("AI", "REPLACE") and last.reduce_only:
        return "AI_" + last.action
    return None


def _additions(item, orders, seeded, decisions):
    """Count an executed intent once, even across partial fills and replacements."""
    commands = sum(action == "ADD" for action, _ in decisions)
    if "adverse_adds" not in item:
        # Old ledgers only tracked explicit ADD commands, not adverse intent use.
        return dict(add_count=commands)
    # The first actually filled OPEN leg owns the entry. Any other filled
    # entry leg counts against the same limits as an ADD (Plan.counts_as_add).
    primary = None if seeded or not orders else orders[0].intent_id
    intents = {
        o.intent_id for o in orders if o.action in ("OPEN", "ADD") and o.intent_id != primary
    }
    return dict(add_count=len(intents), add_decisions=commands, adverse_adds=item["adverse_adds"])


def ledger_summary(rounds):
    """Account facts for every closed round, separate from any comparison sample."""
    closed = [r for r in rounds if not r["seeded"] and r["closed_ms"] is not None]
    examples = []
    for row in closed[-6:]:
        fact = {k: row[k] for k in (
            "side", "opened_ms", "closed_ms", "exit_reason", "net_usd", "fees_usd",
            "funding_usd", "uncertain", "add_count", "reduce_count",
        )}
        fact.update(row.get("prices", {}))
        if row["uncertain"]:
            entry = row.get("entry_context", {})
            fact.update({k: entry[k] for k in ("initial_stop", "horizon_min", "basis_tf") if k in entry})
            for key in ("entry_why", "invalid_if"):
                if row.get(key):
                    fact[key] = row[key][:100]
        examples.append(fact)
    with localcontext(CONTEXT):
        return dict(
            closed=len(closed), omitted=len(closed) - len(examples), examples=examples,
            net_usd=sum((r["net_usd"] for r in closed), ZERO),
            fees_usd=sum((r["fees_usd"] for r in closed), ZERO),
            funding_usd=sum((r["funding_usd"] for r in closed), ZERO),
        )


def summarize_rounds(state: State, results, *, start_ms, end_ms, excursions) -> list[dict]:
    """Select closes in [start_ms, end_ms) and open inventory at the cut.

    State and excursions must already be cut before end_ms. The amounts and
    counts span each entire round, including any portion before start_ms.
    Entry metadata belongs to the original filled OPEN, even after a switch.
    """
    selected = {r["plan_id"]: r for r in state.rounds if start_ms <= r["closed_ms"] < end_ms}
    plan = state.plan
    if plan and state.account.qty and plan.started_ms is not None and plan.started_ms < end_ms:
        selected[plan.plan_id] = dict(
            opened_ms=plan.started_ms, closed_ms=None, reason=None, uncertain=plan.uncertain
        )
        if state.config.strategy:
            selected[plan.plan_id]["adverse_adds"] = len(plan.adverse_intents)
    if not selected:
        return []

    openings = {
        r.get("entry_command_id", r["command_id"]): r
        for r in results
        if r["at_ms"] < end_ms and r["action"] == "OPEN" and r["outcome"] == "APPROVED"
    }
    # Use the root to count original decisions, but attribute actual entry
    # and exit to the last decision that authorized the fill. Only expiry
    # children inherit their immediate parent's instructions automatically.
    roots = {}
    for oid, order in state.orders.items():
        if order.plan_id in selected:
            roots[oid] = roots.get(order.parent) if order.parent else order
    fills, funding = defaultdict(list), defaultdict(list)
    for f in state.fills:
        if f["plan_id"] in selected:
            fills[f["plan_id"]].append(f)
    for payment in state.funding:
        if payment["plan_id"] in selected:
            funding[payment["plan_id"]].append(payment["amount"])

    rows = []
    with localcontext(CONTEXT):
        for pid, item in selected.items():
            trades = fills[pid]
            seeded = pid == state.seed_plan
            sign = state.seed_qty if seeded else trades[0]["side"] if trades else None
            orders = [state.orders[f["order_id"]] for f in trades]
            orders = [state.orders[o.parent] if o.origin == "EXPIRY" else o for o in orders]
            decisions = {
                (o.action, roots[o.order_id].command_id)
                for o in orders
                if (o.origin in ("AI", "REPLACE") or o.usage == "DEFENSIVE_TRIM")
                and not (o.action == "ADD" and roots[o.order_id].action == "OPEN")
            }
            fees = sum((f["fee"] for f in trades), ZERO)
            paid = sum(funding[pid], ZERO)
            start, stop = item["opened_ms"], item["closed_ms"]
            if stop is not None:
                net = item["net"]  # Includes late funding credited to this round.
            elif state.fresh("Mark") and end_ms - 1 - state.mark_ms <= state.config.stale_ms:
                booked = sum((f["realized"] for f in trades), ZERO) - fees + paid
                net = booked + state.account.unrealized(state.mark)
            else:
                net = None
            obs = excursions.get(pid, {})
            # The observer starts both extrema at zero even before its first sample.
            sampled = obs.get("mark_low") is not None
            rows.append(
                dict(
                    plan_id=pid,
                    seeded=seeded,
                    side=("LONG" if sign > 0 else "SHORT") if sign else None,
                    opened_ms=start,
                    closed_ms=stop,
                    cross_window=start < start_ms,
                    held_ms=(end_ms if stop is None else stop) - start,
                    net_usd=net,
                    **({"prices": round_prices(trades)} if stop is not None and not seeded else {}),
                    fees_usd=fees,
                    funding_usd=paid,
                    mfe_usd=obs.get("mfe_usd") if sampled else None,
                    mae_usd=obs.get("mae_usd") if sampled else None,
                    **_additions(item, orders, seeded, decisions),
                    reduce_count=sum(action == "REDUCE" for action, _ in decisions),
                    exit_reason=_exit(item["reason"], orders[-1] if orders else None),
                    uncertain=item["uncertain"] or bool(obs.get("uncertain")),
                    **_entry([] if seeded else orders, trades, openings),
                )
            )
    return rows
